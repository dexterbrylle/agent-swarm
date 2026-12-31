"""Bundles and worktrees: complete or absent, never taken from anyone, and rolled back only by their maker."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, ownership, verify
from asw.schema import EventType
from asw.spawn import mission_state
from asw.store import LedgerStore, Transaction

DOMAINS = "".join((Path(__file__).parents[1] / "agentswarm.toml").read_text().partition("\n[domains.")[1:])


def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def project(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n")
    (repo / "tests" / "test_b.py").write_text("def test_b():\n    assert True\n")
    git("init", "-q", cwd=repo)
    git("add", ".", cwd=repo)
    git("commit", "-qm", "one", cwd=repo)
    config = tmp_path / "agentswarm.toml"
    config.write_text(f'[runtime]\nworktree_root = "{tmp_path / "trees"}"\n'
                      '[roles.worker]\nprovider_family = "openai"\nmodel = "m"\n' + DOMAINS)
    monkeypatch.chdir(repo)
    return tmp_path


def start(project, mission="m1", *extra, squad="squad"):
    return cli.main(["start", "o", "--done", "d", "--squad-dir", str(project / squad), "--mission-id", mission,
                     "--config", str(project / "agentswarm.toml"), "--held-out", "tests", *extra])


def bundle_of(project, mission="m1"):
    return project / "trees" / f"{mission}-held-out"


def worktrees(project):
    listing = git("worktree", "list", "--porcelain", cwd=project / "repo")
    return [line.split(" ", 1)[1] for line in listing.splitlines() if line.startswith("worktree ")][1:]


def assert_nothing_left(project):
    trees = project / "trees"
    left = [p for p in trees.rglob("*") if not p.is_dir()] if trees.exists() else []
    assert left == [] and worktrees(project) == []
    assert not bundle_of(project).exists() and not (trees / "m1" / "base").exists()
    assert not [p for p in trees.rglob(".*staging*")]


def failing(real, *, after):
    """``real``, raising on call number ``after`` + 1, once that call's own work is done."""
    calls = []

    def wrapper(*args, **kwargs):
        result = real(*args, **kwargs)
        calls.append(args)
        if len(calls) == after + 1:
            raise OSError("injected")
        return result

    wrapper.calls = calls
    return wrapper


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_a_failed_commit_takes_back_the_bundle_and_the_worktree(project, monkeypatch, error):
    seen = []
    real = Transaction.append

    def append(self, mission_id, event_type, payload=None, role=None):
        if event_type is EventType.MISSION_PLAN:
            seen.append((verify.bundle_digest(bundle_of(project)), worktrees(project)))  # both exist by now
            raise error("injected")
        return real(self, mission_id, event_type, payload, role)

    monkeypatch.setattr(Transaction, "append", append)
    if error is OSError:
        assert start(project) == 2
    else:
        with pytest.raises(KeyboardInterrupt):
            start(project)
    assert len(seen) == 1 and len(seen[0][1]) == 1
    assert_nothing_left(project)
    monkeypatch.setattr(Transaction, "append", real)
    assert LedgerStore(project / "squad").events() == []
    assert start(project) == 0  # and the same command then works


@pytest.mark.parametrize("module, name, after", [
    (verify, "_write_member", 0), (verify, "_write_member", 1), (verify, "_write_member", 2),  # files, manifest
    (ownership, "publish", 0), (os, "mkdir", 0),
])
def test_a_failure_at_each_step_leaves_no_part_of_a_bundle(project, monkeypatch, module, name, after):
    target = project / "elsewhere" / "bundle"
    target.parent.mkdir()
    broken = failing(getattr(module, name), after=after)
    monkeypatch.setattr(module, name, broken)
    if module is ownership:
        monkeypatch.setattr(verify, name, broken)
    with pytest.raises(OSError, match="injected"):
        verify.lock_held_out_bundle([Path("tests")], target, repo_root=project / "repo")
    monkeypatch.undo()
    if name == "publish":  # the failure came after publication: the caller of publish never learned it owned it
        assert verify.bundle_digest(target)
    else:
        assert not target.exists()
    if name != "mkdir":
        assert [p.name for p in target.parent.iterdir()] in ([], ["bundle"])


def test_a_failed_worktree_creation_takes_back_the_bundle(project, monkeypatch):
    real = cli._git

    def broken(directory, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            assert verify.bundle_digest(bundle_of(project))
            real(directory, *args, **kwargs)
            raise RuntimeError("injected")
        return real(directory, *args, **kwargs)

    monkeypatch.setattr(cli, "_git", broken)
    assert start(project) == 2
    assert_nothing_left(project)


def test_an_interrupt_after_the_commit_keeps_what_the_mission_uses(project, monkeypatch):
    """The ledger decides: once the plan is committed its bundle and base are the mission's."""
    real = LedgerStore.transaction

    from contextlib import contextmanager

    @contextmanager
    def interrupted(self, *args, **kwargs):
        with real(self, *args, **kwargs) as tx:
            before = len(tx.events())
            yield tx
            wrote = len(tx.events()) > before
        if wrote:
            raise KeyboardInterrupt

    monkeypatch.setattr(LedgerStore, "transaction", interrupted)
    with pytest.raises(KeyboardInterrupt):
        start(project)
    monkeypatch.undo()
    defaults = mission_state(LedgerStore(project / "squad").events("m1")).defaults
    assert verify.bundle_digest(Path(defaults["held_out_bundle"]))
    assert Path(defaults["base_dir"], ".git").exists()


def test_rollback_spares_whatever_replaced_our_bundle(project, monkeypatch):
    bundle, real = bundle_of(project), Transaction.append

    def append(self, mission_id, event_type, payload=None, role=None):
        if event_type is EventType.MISSION_PLAN:
            bundle.chmod(0o700)
            bundle.rename(project / "moved")
            bundle.mkdir()
            (bundle / "someone-elses").write_text("x")
            raise OSError("injected")
        return real(self, mission_id, event_type, payload, role)

    monkeypatch.setattr(Transaction, "append", append)
    assert start(project) == 2
    assert (bundle / "someone-elses").read_text() == "x"


def test_a_bundle_that_is_already_there_is_never_replaced_or_removed(project, capsys):
    verify.lock_held_out_bundle([Path("tests/test_a.py")], bundle_of(project), repo_root=project / "repo")
    before = verify.bundle_digest(bundle_of(project))
    assert start(project) == 2
    assert verify.bundle_digest(bundle_of(project)) == before and worktrees(project) == []
    assert not (project / "squad").exists()


def together(count, call):
    barrier, results = threading.Barrier(count), [None] * count

    def run(index):
        barrier.wait()
        results[index] = call(index)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_publishing_to_one_path_at_once_has_one_winner(project):
    target = project / "shared"
    names = ["tests/test_a.py", "tests/test_b.py"]

    def lock(index):
        try:
            return verify.lock_held_out_bundle([Path(names[index % 2])], target, repo_root=project / "repo")
        except ValueError:
            return None

    for _ in range(5):
        won = [manifest for manifest in together(6, lock) if manifest]
        assert len(won) == 1
        assert json.loads((target / "manifest.json").read_text()) == won[0]
        assert verify.verify_held_out_manifest(target) == (True, [])
        assert not list(project.glob(".shared*"))
        ownership._delete_tree(target, ownership._identity(target))


@pytest.mark.parametrize("own_bundles", [False, True])
def test_competing_starts_leave_the_winners_resources_whole(project, own_bundles):
    """Real processes: the loser's rollback must not touch the winner's bundle or base worktree."""
    gate = project / "gate"
    script = ("import os, sys, time\nfrom asw import cli\nprint('ready', flush=True)\n"
              f"while not os.path.exists({str(gate)!r}): time.sleep(0.001)\nraise SystemExit(cli.main(sys.argv[1:]))")
    procs = []
    for i in range(4):
        extra = ["--bundle-dir", str(project / f"bundle-{i}")] if own_bundles else []
        procs.append(subprocess.Popen(
            [sys.executable, "-c", script, "start", "o", "--done", "d", "--squad-dir", str(project / "squad"),
             "--mission-id", "m1", "--config", str(project / "agentswarm.toml"), "--held-out", "tests", *extra],
            stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])}))
    for proc in procs:
        assert proc.stdout.readline() == "ready\n"
    gate.touch()
    output = [proc.communicate(timeout=60)[0] for proc in procs]
    codes = [proc.returncode for proc in procs]
    assert sorted(codes) == [0, 2, 2, 2], output
    events = LedgerStore(project / "squad").events("m1")
    assert [e.event_type for e in events] == [EventType.MISSION_INIT, EventType.MISSION_PLAN]
    defaults = mission_state(events).defaults
    assert verify.bundle_digest(Path(defaults["held_out_bundle"])) == events[1].payload[cli.BUNDLE_PIN]
    assert worktrees(project) == [defaults["base_dir"]]
    assert git("status", "--porcelain", cwd=defaults["base_dir"]) == ""
    if own_bundles:
        assert [p for p in project.glob("bundle-*")] == [project / f"bundle-{codes.index(0)}"]


def test_concurrent_amendments_pin_one_bundle_and_keep_it(project):
    code = cli.main(["start", "o", "--done", "d", "--squad-dir", str(project / "squad"), "--mission-id", "m1",
                     "--config", str(project / "agentswarm.toml")])
    assert code == 0
    codes = together(4, lambda i: cli.main([
        "start", "--amend", "--squad-dir", str(project / "squad"), "--mission-id", "m1", "--held-out", "tests",
        *(["--bundle-dir", str(project / f"b{i}")] if i else [])]))
    assert sorted(codes) == [0, 2, 2, 2]
    events = LedgerStore(project / "squad").events("m1")
    pins = [e.payload for e in events if e.payload.get(cli.BUNDLE_PIN)]
    assert len(pins) == 1
    kept = Path(pins[0]["defaults"]["held_out_bundle"])
    assert verify.bundle_digest(kept) == pins[0][cli.BUNDLE_PIN]
    assert [p for p in [bundle_of(project), *project.glob("b[0-9]")] if p.exists()] == [kept]


def test_staging_left_by_a_killed_command_is_removed_and_a_live_one_is_not(project):
    target = project / "elsewhere" / "bundle"
    script = f"""
import time
from pathlib import Path
from asw.ownership import staged_directory
with staged_directory(Path({str(target)!r})) as staging:
    (staging / "part").write_text("x"); print("staged", flush=True); time.sleep(60)
"""
    env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])}
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert proc.stdout.readline() == "staged\n"
        with ownership.staged_directory(target):
            assert len(list(target.parent.iterdir())) == 2  # theirs and ours
        assert len(list(target.parent.iterdir())) == 1
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait()
    assert not target.exists() and len(list(target.parent.iterdir())) == 1
    verify.lock_held_out_bundle([Path("tests")], target, repo_root=project / "repo")
    assert [p.name for p in target.parent.iterdir()] == ["bundle"]


# --- worker worktrees -------------------------------------------------------


def begin(project):
    assert cli.main(["start", "o", "--done", "d", "--squad-dir", str(project / "squad"), "--mission-id", "m1",
                     "--config", str(project / "agentswarm.toml")]) == 0


def spawn(project, script="import time; time.sleep(60)", role="coder"):
    return cli.main(["spawn", role, "slice", "--write", "--squad-dir", str(project / "squad"), "--mission-id", "m1",
                     "--command-json", json.dumps([sys.executable, "-c", script])])


def reap(project, role="coder"):
    return cli.main(["reap", "--role", role, "--squad-dir", str(project / "squad"), "--mission-id", "m1"])


def test_spawning_a_role_twice_at_once_never_removes_the_running_workers_tree(project):
    begin(project)
    marker = project / "trees" / "m1" / "coder" / "written"
    for _ in range(3):
        codes = together(3, lambda i: spawn(
            project, "import time; open('written', 'w').write('x'); time.sleep(60)"))
        assert sorted(codes) == [0, 2, 2]
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.read_text() == "x"
        assert reap(project) == 0
        marker.unlink()


def test_a_spawn_that_lost_the_race_cannot_replace_the_winners_clean_tree(project, monkeypatch):
    """The second spawn passed every check before the first one recorded its worker."""
    begin(project)
    real, first = cli._make_worker_worktree, []

    def slow(*args):
        if not first:
            first.append(True)
            assert spawn(project) != 0  # the whole second spawn runs inside the first one's window
        return real(*args)

    monkeypatch.setattr(cli, "_make_worker_worktree", slow)
    assert spawn(project) == 0
    state = mission_state(LedgerStore(project / "squad").events("m1"))
    assert state.spawns_used == 1 and (project / "trees" / "m1" / "coder" / ".git").exists()
    assert reap(project) == 0


def test_abort_reaps_and_prunes_a_worker_spawned_meanwhile(project, monkeypatch):
    begin(project)
    assert spawn(project) == 0
    real = cli._prune_worktrees
    spawned = [False]

    def late(store, mission_id):
        first = not spawned[0]
        if first:
            spawned[0] = True
            assert spawn(project) == 0  # relaunched after the abort reaped it, before it prunes
        result = real(store, mission_id)
        if first:
            assert (project / "trees" / "m1" / "coder" / ".git").exists()  # prune spared the live worker
        return result

    monkeypatch.setattr(cli, "_prune_worktrees", late)
    assert cli.main(["reap", "--abort", "--squad-dir", str(project / "squad"), "--mission-id", "m1"]) == 0
    assert spawned[0] and cli.read_current(project / "squad") is None
    assert not (project / "trees" / "m1" / "coder" / ".git").exists()
    assert not (project / "trees" / "m1" / "base").exists()
    assert reap(project) == 0


# --- the held-out tests are run once on plain base ------------------------------

PYTEST_LINE = f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider tests"
HELD_MARKER = "held-marker-91b7"


def base_check(project, mission="m1"):
    plans = [e.payload for e in LedgerStore(project / "squad").events(mission) if e.event_type is EventType.MISSION_PLAN]
    return [p["held_out_base_check"] for p in plans if "held_out_base_check" in p]


def add_held_test(project, body):
    """Uncommitted, so it is in the bundle and not in the base worktree."""
    (project / "repo" / "tests" / "test_heldsecretname.py").write_text(f"def test_held():\n    {body}\n")


@pytest.mark.parametrize("body, command, expected", [
    ("assert True", PYTEST_LINE, {"status": "passes_on_base", "exit_code": 0}),
    (f"print('{HELD_MARKER}'); assert False", PYTEST_LINE, {"status": "fails_on_base", "exit_code": 1}),
    ("import no_such_module_yet", PYTEST_LINE, {"status": "inconclusive", "exit_code": 1}),
    ("assert True", "no-such-program-91b7", {"status": "inconclusive", "exit_code": None}),
    ("assert True", None, {"status": "not_run", "exit_code": None}),
])
def test_start_runs_the_held_out_tests_on_base_and_records_only_status_and_exit_code(
        project, capsys, body, command, expected):
    add_held_test(project, body)
    assert start(project, "m1", *(["--test", command] if command else [])) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["held_out_base_check"] == expected and base_check(project) == [expected]
    recorded = json.dumps([e.payload for e in LedgerStore(project / "squad").events("m1")])
    for secret in (HELD_MARKER, "test_heldsecretname"):
        assert secret not in out and secret not in recorded


def test_amend_runs_the_recorded_test_command_on_base(project, capsys):
    add_held_test(project, "assert False")
    flags = ["--squad-dir", str(project / "squad"), "--mission-id", "m1"]
    assert cli.main(["start", "o", "--done", "d", *flags, "--config", str(project / "agentswarm.toml"),
                     "--test", PYTEST_LINE]) == 0
    assert base_check(project) == []  # no bundle, no key
    capsys.readouterr()
    assert cli.main(["start", "--amend", *flags, "--held-out", "tests"]) == 0
    expected = {"status": "fails_on_base", "exit_code": 1}
    assert json.loads(capsys.readouterr().out)["held_out_base_check"] == expected == base_check(project)[0]


@pytest.mark.parametrize("amend", [False, True])
def test_an_interrupted_base_check_rolls_back(project, monkeypatch, amend):
    flags = ["--squad-dir", str(project / "squad"), "--mission-id", "m1"]
    if amend:
        assert cli.main(["start", "o", "--done", "d", *flags, "--config", str(project / "agentswarm.toml"),
                         "--test", PYTEST_LINE]) == 0

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(verify, "_run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        if amend:
            cli.main(["start", "--amend", *flags, "--held-out", "tests"])
        else:
            start(project, "m1", "--test", PYTEST_LINE)
    if amend:
        assert not bundle_of(project).exists() and base_check(project) == []
    else:
        assert_nothing_left(project)


def test_a_base_check_that_cannot_prepare_names_no_held_out_file(project, monkeypatch, capsys):
    add_held_test(project, "assert True")
    real = verify._clear_for

    def refuse(tree, relative):
        if "heldsecretname" in relative:
            raise OSError(f"cannot write {tree}/{relative}")
        return real(tree, relative)

    monkeypatch.setattr(verify, "_clear_for", refuse)
    assert start(project, "m1", "--test", PYTEST_LINE) == 2
    out = capsys.readouterr()
    assert "held-out base check" in out.out and "heldsecretname" not in out.out + out.err
    assert_nothing_left(project)


@pytest.mark.parametrize("command, warned", [("true", True), ("test -f src/done", False)])
def test_finish_warns_when_the_held_out_tests_already_passed_on_base(project, capsys, command, warned):
    assert start(project, "m1", "--test", command) == 0
    (project / "repo" / "src").mkdir()
    (project / "repo" / "src" / "done").write_text("")  # the work: what G3 takes from the head
    capsys.readouterr()
    finish = ["finish", "--squad-dir", str(project / "squad"), "--mission-id", "m1"]
    assert cli.main(finish) == 0
    warnings = json.loads(capsys.readouterr().out)["warnings"]
    assert ["already passed on base" in w for w in warnings] == ([True] if warned else [])
    assert cli.main(finish) == 0
    assert json.loads(capsys.readouterr().out)["warnings"] == warnings


def test_web_start_allows_for_the_base_check():
    from asw import web_lead

    assert web_lead._start_timeout("pytest", ["tests"]) == web_lead._START_SPAWN_TIMEOUT + 120.0
    assert web_lead._start_timeout(None, ["tests"]) == web_lead._START_SPAWN_TIMEOUT
