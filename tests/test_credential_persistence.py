"""Synthetic credentials go in through every door of a real dispatch; none may be on disk afterwards.

Workers are real subprocesses. ``leaks`` reads the raw bytes of every file asw left, so the SQLite
pages, the WAL, logs, briefs, results and sidecars are all covered by one check.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, logfilter, spawn
from asw.logfilter import StreamSanitizer, filter_command, sanitized_tail
from asw.redact import REDACTED_SECRET, redact_text, sensitive_env_values
from asw.schema import EventType
from asw.store import LedgerStore

TOKEN = "sk-ant-synthetic-ABCDEFGH1234"
LITERAL = "correct-horse-battery-staple"  # looks like nothing; known only from the environment
PEM = "-----BEGIN PRIVATE KEY-----\nMIIsynthetic0123456789\nQUJDREVGsynthetic\n-----END PRIVATE KEY-----"
SECRETS = (TOKEN, LITERAL, "MIIsynthetic0123456789", "QUJDREVGsynthetic")
CODER = {"role": "coder", "status": "PASS", "summary": f"used {TOKEN} and {LITERAL}", "claims": [
    {"claim_id": "c1", "summary": f"key {TOKEN}", "verdict": "INCONCLUSIVE",
     "evidence": {"mode": "REPLAY_VERIFIED", "command": f"curl -H 'x-api-key: {TOKEN}' https://h"}}]}


def leaks(root: Path) -> list[str]:
    found = []
    for path in root.rglob("*"):
        mode = path.lstat().st_mode
        assert not stat.S_ISFIFO(mode), f"capture left behind: {path}"
        assert not (stat.S_ISREG(mode) and mode & 0o077), f"readable by others: {path}"
        data = path.read_bytes() if stat.S_ISREG(mode) else b""
        for secret in SECRETS:
            if secret.encode() in data or secret.lower() in path.name.lower():
                found.append(f"{secret} in {path.relative_to(root)}")
    return found


@pytest.fixture
def squad(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNTH_VENDOR_API_KEY", LITERAL)
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "agentswarm.toml"
    domains = (Path(__file__).parents[1] / "agentswarm.toml").read_text().partition("\n[domains.")
    config.write_text('[roles.worker]\nprovider_family = "openai"\nmodel = "codex-model"\n'
                      '[roles.google]\nprovider_family = "google"\nmodel = "gemini-model"\n' + domains[1] + domains[2])
    return tmp_path / "squad"


def asw(squad, capsys, *argv):
    code = cli.main([argv[0], "--squad-dir", str(squad), *argv[1:]])
    out = capsys.readouterr()
    assert not any(secret in out.out + out.err for secret in SECRETS), "printed a credential"
    return code, out.out


def start(squad, capsys, *extra, mission="m1"):
    code, out = asw(squad, capsys, "start", "Objective", "--done", "done", "--mission-id", mission, *extra)
    assert code == 0, out


def stub(tmp_path, monkeypatch, name, script):
    """A fake vendor CLI on PATH, so the real argv, stdin and sidecar handling run."""
    directory = tmp_path / "bin"
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(script))
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")


def worker_command(script):
    return json.dumps([sys.executable, "-c", textwrap.dedent(script)])


# Workers rebuild the secrets from pieces: asw refuses a command that contains one.
PIECES = f"""
import json, os, sys, time
token = "sk-ant-" + "synthetic-ABCDEFGH1234"
literal = "-".join(["correct", "horse", "battery", "staple"])
pem = {PEM[::-1]!r}[::-1]
result = json.loads({json.dumps(CODER).replace(TOKEN, "TOK").replace(LITERAL, "LIT")!r}
                    .replace("TOK", token).replace("LIT", literal))
"""


def test_a_successful_worker_leaves_no_credential_anywhere(squad, capsys):
    start(squad, capsys)
    script = PIECES + """
for part in (token[:9], token[9:] + "\\n", "x " + literal[:11], literal[11:] + "\\n"):
    os.write(1, part.encode()); time.sleep(0.03)
for part in (token[:20], token[20:] + " on stderr\\n"):
    os.write(2, part.encode()); time.sleep(0.03)
print(pem)
print(json.dumps({"nested": json.dumps({"k": "line\\n" + token, "p": pem})}))
print(json.dumps(result), flush=True)
"""
    code, out = asw(squad, capsys, "spawn", "coder", f"Deploy with {TOKEN} and {LITERAL}\n{PEM}",
                    "--command-json", worker_command(script))
    assert code == 0, out
    log = Path(json.loads(out)["spawn"]["log_path"])
    code, out = asw(squad, capsys, "collect", "coder", "--wall-timeout", "30")
    assert code == 0, out
    assert leaks(squad) == []
    text = log.read_text()
    assert text.count(REDACTED_SECRET) >= 6 and "on stderr" in text
    assert json.loads(json.loads(text.splitlines()[-2])["nested"])["k"] == f"line\n{REDACTED_SECRET}"
    for argv in (["status"], ["status", "--write-resume"], ["decide", "--role", "lead", "--what", f"use {TOKEN}", "--why", LITERAL, "--evidence", PEM, "--result", TOKEN]):
        assert asw(squad, capsys, *argv)[0] == 0
    assert leaks(squad) == []


@pytest.mark.parametrize("ending", ["exit", "timeout", "stall", "reap", "fail", "malformed"])
def test_unsuccessful_endings_and_a_retry_leave_none_either(squad, capsys, ending):
    start(squad, capsys)
    script = PIECES + {
        "exit": "print(literal); sys.exit(token)",
        "malformed": "print('{\"role\": \"coder\", \"summary\": \"' + token + literal)",
    }.get(ending, "sys.stdout.write(token + '\\n' + pem[:60]); sys.stdout.flush(); time.sleep(60)")
    for _ in range(2):
        code, out = asw(squad, capsys, "spawn", "coder", "slice", "--command-json", worker_command(script))
        assert code == 0, out
        log = Path(json.loads(out)["spawn"]["log_path"])
        deadline = time.monotonic() + 10
        while not log.read_bytes() and time.monotonic() < deadline:
            time.sleep(0.01)
        argv = {"timeout": ["collect", "coder", "--wall-timeout", "0"],
                "stall": ["collect", "coder", "--stall", "0.2"],
                "reap": ["reap", "--role", "coder", "--reason", f"it printed {TOKEN} {LITERAL}"],
                "fail": ["collect", "coder", "--fail", f"it printed {TOKEN} {LITERAL}"]}.get(ending, ["collect", "coder"])
        asw(squad, capsys, *argv)
        if ending == "fail":
            asw(squad, capsys, "reap", "--role", "coder", "--reason", "gone")
        assert REDACTED_SECRET in log.read_text()
        assert leaks(squad) == []


def test_filtering_goes_on_after_the_spawning_command_has_exited(squad, capsys, tmp_path):
    start(squad, capsys)
    go = tmp_path / "go"
    script = PIECES + f"""
while not os.path.exists({str(go)!r}): time.sleep(0.01)
print(token, literal); print(json.dumps(result), flush=True)
"""
    done = subprocess.run(
        [sys.executable, "-m", "asw.cli", "spawn", "coder", "slice", "--squad-dir", str(squad),
         "--command-json", worker_command(script)],
        capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])})
    assert done.returncode == 0, done.stdout + done.stderr
    go.touch()
    code, out = asw(squad, capsys, "collect", "coder", "--wall-timeout", "30")
    assert code == 0, out
    assert Path(json.loads(done.stdout)["spawn"]["log_path"]).read_text().count(REDACTED_SECRET) >= 4
    assert leaks(squad) == []


CODEX = PIECES + """
out = sys.argv[sys.argv.index("-o") + 1]
brief = sys.stdin.read()
assert token not in brief and "Deploy" in brief
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}}))
"""


@pytest.mark.parametrize("write", [
    "open(out, 'w').write(json.dumps(result))",
    "tmp = out + '.new'; open(tmp, 'w').write(json.dumps(result)); os.replace(tmp, out)",  # replaces the FIFO
    "f = open(out, 'w'); f.write('x' * 300000 + '\\n'); f.write(json.dumps(result)); f.close()",
])
def test_codex_sidecar_is_published_sanitized_and_the_capture_removed(squad, capsys, tmp_path, monkeypatch, write):
    stub(tmp_path, monkeypatch, "codex", CODEX + write)
    start(squad, capsys)
    code, out = asw(squad, capsys, "spawn", "coder", f"Deploy with {TOKEN}", "--role-profile", "worker")
    assert code == 0, out
    log = Path(json.loads(out)["spawn"]["log_path"])
    code, out = asw(squad, capsys, "collect", "coder", "--wall-timeout", "30")
    assert code == 0, out
    assert json.loads(out)["event"]["payload"]["result"]["tokens_used"] == 10
    assert REDACTED_SECRET in spawn.codex_output_path_for(log).read_text()
    assert not spawn.codex_capture_path_for(log).parent.exists()
    assert leaks(squad) == []


def test_a_killed_filter_leaves_a_capture_that_collection_deletes_unread(squad, capsys, tmp_path, monkeypatch):
    stub(tmp_path, monkeypatch, "codex", CODEX + """
tmp = out + ".new"; open(tmp, "w").write(json.dumps(result)); os.replace(tmp, out)
print("written", flush=True); time.sleep(60)
""")
    start(squad, capsys)
    _, out = asw(squad, capsys, "spawn", "coder", "Deploy", "--role-profile", "worker")
    record = json.loads(out)["spawn"]
    log = Path(record["log_path"])
    deadline = time.monotonic() + 20
    while "written" not in log.read_text():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    capture = spawn.codex_capture_path_for(log)
    assert capture.parent.stat().st_mode & 0o777 == 0o700
    os.killpg(record["pgid"], signal.SIGKILL)
    code, _ = asw(squad, capsys, "collect", "coder", "--wall-timeout", "30")
    assert code != 0 and not capture.parent.exists()
    assert leaks(squad) == []


def test_agy_takes_the_brief_as_an_argument_and_gets_the_sanitized_one(squad, capsys, tmp_path, monkeypatch):
    seen = tmp_path / "argv.json"
    stub(tmp_path, monkeypatch, "agy", f"import json, sys; open({str(seen)!r}, 'w').write(json.dumps(sys.argv))")
    start(squad, capsys)
    code, out = asw(squad, capsys, "spawn", "coder", f"Deploy with {TOKEN} {LITERAL}", "--role-profile", "google")
    assert code == 0, out
    asw(squad, capsys, "collect", "coder", "--wall-timeout", "30")
    text = seen.read_text()
    assert "Deploy with" in text and not any(secret in text for secret in SECRETS)
    assert leaks(squad) == []


@pytest.mark.parametrize("argv", [
    ["start", "O", "--done", "d", "--mission-id", TOKEN],
    ["start", "O", "--done", "d", "--test", f"curl -H 'x-api-key: {TOKEN}' https://h"],
    ["start", "O", "--done", "d", "--test", "curl 'sk-ant-'synthetic-ABCDEFGH1234"],
    ["start", "O", "--done", "d", "--test", f"MY_PASSWORD={LITERAL} pytest"],
    ["start", "O", "--done", "d", "--test-timeout", TOKEN],
    ["start", "O", "--done", "d", f"--{TOKEN}"],
])
def test_start_refuses_credentials_before_creating_anything(squad, capsys, argv):
    assert asw(squad, capsys, *argv)[0] != 0
    assert not squad.exists()


@pytest.mark.parametrize("argv", [
    ["spawn", TOKEN, "slice", "--command-json", '["true"]'],
    ["spawn", "coder", "slice", "--command-json", json.dumps(["curl", "-H", f"x-api-key: {TOKEN}"])],
    ["spawn", "coder", "slice", "--command-json", json.dumps(["sh", "-c", "curl 'sk-ant-'synthetic-ABCDEFGH1234"])],
    ["spawn", "coder", "slice", "--command-json", json.dumps({"k": TOKEN})],
    ["finish", "--held-out-bundle", "b", "--base-repo", "r", "--test", f"run {TOKEN}"],
    ["finish", "--held-out-bundle", "b", "--base-repo", "r", "--g3-cmd-json", json.dumps(["run", TOKEN])],
])
def test_commands_and_roles_with_credentials_record_and_run_nothing(squad, capsys, argv):
    start(squad, capsys)
    before = LedgerStore(squad).events()
    assert asw(squad, capsys, *argv)[0] != 0
    assert LedgerStore(squad).events() == before and leaks(squad) == []


def test_a_generated_mission_id_comes_from_the_sanitized_objective(squad, capsys):
    code, out = asw(squad, capsys, "start", f"Rotate {TOKEN} now", "--done", "d")
    assert code == 0
    assert json.loads(out)["mission_id"] == "rotate-redacted-secret-now"
    assert leaks(squad) == []


def test_a_recorded_command_with_a_credential_is_never_run(tmp_path, capsys, squad):
    """A ledger written by an earlier version. The raw row stays; nothing executes it or prints it."""
    ran = tmp_path / "ran"
    from asw.verify import run_clean_base_g3

    for name in ("base", "head", "bundle"):
        (tmp_path / name).mkdir()
    report = run_clean_base_g3(tmp_path / "base", tmp_path / "head", tmp_path / "bundle",
                               ["sh", "-c", f"touch {ran}; echo {TOKEN}"])
    assert not report["passed"] and "credential" in report["reason"] and not ran.exists()


def test_every_appended_payload_is_sanitized_even_if_a_caller_forgets(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNTH_VENDOR_API_KEY", LITERAL)
    store = LedgerStore.init(tmp_path / "s")
    with pytest.raises(ValueError, match="credential"):
        store.append(TOKEN, EventType.MISSION_INIT)
    store.append("m", EventType.MISSION_INIT, {"objective": {TOKEN: [LITERAL, PEM]}})
    assert leaks(tmp_path / "s") == []


# --- the filter itself ------------------------------------------------------


def sanitize(data: bytes, sizes, secrets=(LITERAL,)):
    sanitizer, out, position = StreamSanitizer(secrets), [], 0
    while position < len(data):
        size = next(sizes)
        out.append(sanitizer.feed(data[position:position + size]))
        position += size
    return b"".join([*out, sanitizer.finish()])


TEXT = f"é {TOKEN} ✓\n{PEM}\nafter {LITERAL}\n" + json.dumps({"k": f"a\n{TOKEN}", "p": PEM}) + "\nlast " + TOKEN


@pytest.mark.parametrize("size", [1, 2, 3, 7, 29, 64, 100000])
def test_every_read_boundary_gives_the_same_text(size):
    expected = redact_text(TEXT, env={"X_API_KEY": LITERAL})
    assert sanitize(TEXT.encode(), iter(lambda: size, 0)).decode() == expected


def test_a_key_cut_short_is_withheld_and_the_text_after_it_kept():
    cut = PEM.rsplit("\n", 1)[0]
    out = sanitize((cut + '\n{"role": "r"}\nMore words\n').encode(), iter(lambda: 5, 0)).decode()
    assert out.endswith('{"role": "r"}\nMore words\n') and "synthetic" not in out


def test_a_line_longer_than_the_buffer_is_released_in_parts_without_a_leak(monkeypatch):
    monkeypatch.setattr(logfilter, "MAX_LINE", 100_000)
    unit = ("filler words " * 300 + TOKEN + " " + LITERAL + " ").encode()
    data = unit * 200
    sanitizer, out, most = StreamSanitizer((LITERAL,)), [], 0
    for start_ in range(0, len(data), 8192):
        out.append(sanitizer.feed(data[start_:start_ + 8192]))
        most = max(most, sanitizer._held)
    text = b"".join([*out, sanitizer.finish()]).decode()
    assert most <= 100_000 + logfilter.OVERLAP + 8192
    assert not any(secret in text for secret in SECRETS) and text.count(REDACTED_SECRET) == 400
    assert text.replace(REDACTED_SECRET, "").replace(" ", "") == "fillerwords" * 60000


def test_binary_output_passes_through_unchanged():
    data = bytes(range(256)) * 50
    assert sanitize(data, iter(lambda: 13, 0)) == data


def test_a_tail_is_redacted_before_it_is_cut(tmp_path):
    path = tmp_path / "out"
    path.write_text("x" * 5000 + "\n" + LITERAL + "y" * 3985)
    with path.open("rb") as stream:
        tail = sanitized_tail(stream, 4000, (LITERAL,))
    assert len(tail) == 4000 and tail.endswith("y" * 3985) and "staple" not in tail


@pytest.mark.parametrize("code, expected", [("sys.exit(3)", 3), ("os.kill(os.getpid(), 15)", -15),
                                            ("os.kill(os.getpid(), 9)", -9)])
def test_the_exit_status_is_the_workers(code, expected):
    done = subprocess.run(filter_command([sys.executable, "-c", f"import os, sys; print('hi', flush=True); {code}"]),
                          stdout=subprocess.PIPE)
    assert (done.returncode, done.stdout) == (expected, b"hi\n")


def test_the_worker_sees_no_secret_the_filter_knows(monkeypatch, squad, capsys):
    """Values to redact reach the filter through a pipe: not the worker's environment, descriptors or any argv."""
    start(squad, capsys)
    script = """
import json, os, subprocess
table = subprocess.run(["ps", "-o", "command=", "-p", str(os.getppid())], capture_output=True, text=True).stdout
fds = [fd for fd in range(3, 64) if os.path.exists(f"/dev/fd/{fd}")]
word = "-".join(["correct", "horse"])
print(json.dumps({"env": word in str(os.environ), "argv": word in table, "ps": "logfilter" in table}))
"""
    _, out = asw(squad, capsys, "spawn", "coder", "slice", "--command-json", worker_command(script))
    log = Path(json.loads(out)["spawn"]["log_path"])
    asw(squad, capsys, "collect", "coder", "--wall-timeout", "30")
    assert json.loads(log.read_text()) == {"env": False, "argv": False, "ps": True}


def test_a_missing_program_is_still_reported_as_one(squad, capsys):
    start(squad, capsys)
    code, out = asw(squad, capsys, "spawn", "coder", "slice", "--command-json", '["/no/such/program"]')
    assert code != 0 and "FileNotFoundError" in out
    assert LedgerStore(squad).events()[-1].event_type is EventType.WORKER_FAIL


def test_a_child_that_outlives_the_worker_does_not_hold_the_filter(tmp_path):
    started = time.monotonic()
    done = subprocess.run(filter_command(["/bin/sh", "-c", "sleep 12 & echo done"]), stdout=subprocess.PIPE,
                          start_new_session=True)
    assert done.stdout == b"done\n" and time.monotonic() - started < 10


def test_unfinished_lines_still_count_as_progress(tmp_path):
    """The stall check reads the log's modification time; a worker printing dots is not silent."""
    log = tmp_path / "log"
    with log.open("wb") as out:
        proc = subprocess.Popen(filter_command(
            [sys.executable, "-c", "import os, time\nfor _ in range(40): os.write(1, b'.'); time.sleep(0.05)"]), stdout=out)
        seen = set()
        while proc.poll() is None:
            seen.add(log.stat().st_mtime_ns)
            time.sleep(0.02)
    assert len(seen) > 10 and log.read_bytes() == b"." * 40


def test_secrets_of_this_process_are_those_redacted(monkeypatch):
    monkeypatch.setenv("SYNTH_VENDOR_API_KEY", LITERAL)
    assert LITERAL in sensitive_env_values()
