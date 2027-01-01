"""Zero-LLM evidence replay, clean-base held-out G3, and gates G1-G4 (stdlib only).

Everything here that runs a command runs it unsandboxed. G3 isolates *files* (a clean
base tree, immutable held-out tests, a scrubbed environment); it does not contain code
under test, which could still fake success by exiting 0 on import. Because ``HOME``
remains in the base allowlist so language toolchains work, files on disk under ``HOME``
(such as SSH keys or cloud config files) are not isolated without an OS filesystem sandbox.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Callable, Iterable

from asw.evidence import (
    evaluate_g4_evidence,
    replayed_claims,  # noqa: F401  (part of this module's interface)
    unusable_command,
    validate_evidence,
)
from asw.policy import EnvPolicy, git_helper_env, verification_env
from asw.logfilter import sanitized_tail
from asw.ownership import OwnedDirectory, publish, staged_directory
from asw.redact import command_has_secret, redact_text
from asw.schema import ClaimVerdict, EvidenceMode, EvidenceRecord, MissionState
from asw.spawn import check_g1_liveness, is_group_alive
from asw.store import inconclusive_claims, unfilled_checklist

TAIL_CHARS = 4000
NOISE_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".venv"})
# Files that configure the runner or run at interpreter start, wherever they sit.
RUNNER_FILES = frozenset(
    {"conftest.py", "pytest.py", "pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg",
     "sitecustomize.py", "usercustomize.py"}
)
# Head's versions of these are what `replay_code_evidence` runs on base's code.
TEST_DIRS = frozenset({"tests", "test", "__tests__", "spec"})
TEST_NAMES = ("test_*.py", "*_test.*", "*.test.*", "*.spec.*", "conftest.py")
_PYTEST_COMMAND = re.compile(r"(?:^|[\s/;&|])(?:pytest|py\.test)(?=$|[\s;&|])")
_LOAD_FAILURE = re.compile(r"ModuleNotFoundError|ImportError|Cannot find module|Failed to resolve import")
PIN_MISMATCH = "manifest_sha256 mismatch against pre-dispatch pin"
SCRUBBED_ENV = ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTEST_ADDOPTS", "PYTEST_PLUGINS")


@dataclass(frozen=True)
class ReplayResult:
    claim_id: str
    role: str
    verdict: ClaimVerdict
    mode: EvidenceMode
    base_exit_code: int | None
    head_exit_code: int | None
    artifact_hash: str | None
    reason: str
    contrast: str | None = None  # "strong", or "weak" when the contrast proves little
    overlay_exit_code: int | None = None  # head's test files run on base's code


# --- running commands -------------------------------------------------------


def _clean_env(env_policy: EnvPolicy | None = None) -> dict[str, str]:
    """Base allowlist plus the project's passthrough: no worker credential reaches a replay or G3 run."""
    env = {
        key: value
        for key, value in verification_env(env_policy=env_policy).items()
        if key not in SCRUBBED_ENV
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


_ACTIVE_LOCK = threading.Lock()
_ACTIVE_PGIDS: frozenset[int] = frozenset()
_SHUTTING_DOWN = False


def reset_replay_cancel() -> None:
    """Clear cancellation state before starting a replay batch."""
    global _SHUTTING_DOWN
    _SHUTTING_DOWN = False


def kill_active_replays() -> None:
    """Kill every running replay process group (lock-free, safe in a SIGTERM handler)."""
    global _SHUTTING_DOWN
    _SHUTTING_DOWN = True
    for pgid in _ACTIVE_PGIDS:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _run(
    command: list[str] | str,
    cwd: Path,
    timeout_s: float,
    *,
    env_policy: EnvPolicy | None = None,
) -> tuple[int | None, str, str]:
    """``(exit code or None on timeout, stdout tail, stderr tail)``; no process survives."""
    global _ACTIVE_PGIDS
    if _SHUTTING_DOWN:
        return None, "", ""

    # Files, not pipes: a leftover grandchild holding a pipe would block the read.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            command, shell=isinstance(command, str), cwd=cwd, env=_clean_env(env_policy),
            stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True,
        )
        with _ACTIVE_LOCK:
            _ACTIVE_PGIDS = _ACTIVE_PGIDS | {proc.pid}
        try:
            if _SHUTTING_DOWN:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                proc.wait()
                code: int | None = None
            else:
                code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            try:
                if proc.returncode is None or is_group_alive(proc.pid):
                    try:  # our own new session, so this reaches the shell and everything under it
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    proc.wait()
            finally:
                with _ACTIVE_LOCK:
                    _ACTIVE_PGIDS = _ACTIVE_PGIDS - {proc.pid}
        return code, sanitized_tail(out, TAIL_CHARS), sanitized_tail(err, TAIL_CHARS)


# --- I6: evidence replay ----------------------------------------------------


def replay_code_evidence(
    claim_id: str,
    role: str,
    command: list[str] | str,
    *,
    base_dir: Path,
    head_dir: Path,
    timeout_s: float = 60.0,
    env_policy: EnvPolicy | None = None,
) -> ReplayResult:
    """VERIFIED only when the command fails on base and passes on head.

    A failure on plain base may only mean that the test is not there yet, so when test files differ
    between the two Git checkouts, head's tests are also run on base's code, and must fail there.
    That failure counts in full only if the command passes on an equally bare copy of head.
    """

    def result(verdict: ClaimVerdict, reason: str, base: int | None = None, head: int | None = None,
               contrast: str | None = None, overlay: int | None = None):
        return ReplayResult(
            claim_id, role, verdict, EvidenceMode.REPLAY_VERIFIED, base, head, None, redact_text(reason),
            contrast, overlay,
        )

    if not (command and (command.strip() if isinstance(command, str) else True)):
        return result(ClaimVerdict.NOT_VERIFIED, "empty command")
    cmd_text = command if isinstance(command, str) else " ".join(command)
    if command_has_secret(command):
        return result(ClaimVerdict.NOT_VERIFIED, "command contains sensitive credential material")
    if reason := unusable_command(cmd_text):
        return result(ClaimVerdict.NOT_VERIFIED, reason)
    base_dir, head_dir = Path(base_dir), Path(head_dir)
    # A missing directory must not look like "fails on base".
    if not (base_dir.is_dir() and head_dir.is_dir()):
        return result(ClaimVerdict.INCONCLUSIVE, "base or head directory does not exist")
    if base_dir.resolve() == head_dir.resolve():
        return result(ClaimVerdict.NOT_VERIFIED, "base and head are the same directory")
    for side, directory in (("base", base_dir), ("head", head_dir)):
        if refusal := _dirty_checkout_reason(side, directory):
            return result(ClaimVerdict.NOT_VERIFIED, refusal)
    git_dirs = {"base": _inside_repository(base_dir), "head": _inside_repository(head_dir)}
    revisions = {"base": git_head(base_dir), "head": git_head(head_dir)}
    for side in ("base", "head"):
        if revisions[side] is None and git_dirs[side]:
            return result(ClaimVerdict.NOT_VERIFIED, f"{side} HEAD cannot be resolved inside a Git repository")
    try:
        base_code = _run(command, base_dir, timeout_s, env_policy=env_policy)[0]
    except OSError as exc:
        return result(ClaimVerdict.INCONCLUSIVE, f"command could not start: {exc}")
    base_own_untracked: set[str] | None = None
    if git_dirs["base"]:
        base_own_untracked = _untracked_paths(base_dir)
        if base_own_untracked is None:
            return result(ClaimVerdict.NOT_VERIFIED, f"{DIRTY_REFUSAL}git status failed for base checkout {base_dir}",
                          base_code, None)
        _record_own_untracked(base_dir, base_own_untracked)
    # Re-check head right before its own command runs so base cannot poison it.
    if refusal := _dirty_checkout_reason("head", head_dir):
        return result(ClaimVerdict.NOT_VERIFIED, refusal, base_code, None)
    head_before_run = git_head(head_dir)
    if head_before_run is None and git_dirs["head"]:
        return result(ClaimVerdict.NOT_VERIFIED, "head HEAD cannot be resolved inside a Git repository",
                      base_code, None)
    if head_before_run != revisions["head"]:
        return result(ClaimVerdict.NOT_VERIFIED, "head HEAD changed during replay", base_code, None)
    try:
        head_code = _run(command, head_dir, timeout_s, env_policy=env_policy)[0]
    except OSError as exc:
        return result(ClaimVerdict.INCONCLUSIVE, f"command could not start: {exc}")
    if git_dirs["base"] and base_own_untracked is not None:
        base_after_untracked = _untracked_paths(base_dir)
        if base_after_untracked is None:
            return result(ClaimVerdict.NOT_VERIFIED, f"{DIRTY_REFUSAL}git status failed for base checkout {base_dir}",
                          base_code, head_code)
        extra_base = sorted(base_after_untracked - base_own_untracked)
        if extra_base:
            return result(
                ClaimVerdict.NOT_VERIFIED,
                f"{DIRTY_REFUSAL}base checkout {base_dir} changed during replay: {_format_paths(extra_base)}",
                base_code, head_code,
            )
    if git_dirs["head"]:
        head_own_untracked = _untracked_paths(head_dir)
        if head_own_untracked is not None:
            _record_own_untracked(head_dir, head_own_untracked)
    if base_code is None or head_code is None:
        side = "base" if base_code is None else "head"
        return result(ClaimVerdict.INCONCLUSIVE, f"{side} command timed out", base_code, head_code)
    for side, directory, before in (("base", base_dir, revisions["base"]), ("head", head_dir, revisions["head"])):
        after = git_head(directory)
        if after is None and git_dirs[side]:
            return result(ClaimVerdict.NOT_VERIFIED, f"{side} HEAD cannot be resolved inside a Git repository",
                          base_code, head_code)
        if after != before:
            return result(ClaimVerdict.NOT_VERIFIED, f"{side} HEAD changed during replay", base_code, head_code)
    if head_code != 0:
        return result(ClaimVerdict.NOT_VERIFIED, f"head command failed with exit {head_code}",
                      base_code, head_code)
    overlay = (_run_head_tests_on_base(command, base_dir, head_dir, timeout_s, env_policy)
               if git_dirs["base"] and git_dirs["head"] else None)
    only_tests, overlay_code, unproven = overlay or (False, None, None)
    weak = ("head changes only test files, so there is no code change to contrast" if only_tests else unproven)
    if overlay is not None and not weak and overlay_code == 0:
        return result(ClaimVerdict.NOT_VERIFIED, "tautology: head's tests pass on base's code too",
                      base_code, head_code, None, overlay_code)
    # Head's tests failing on base's code is a contrast even when plain base passed, lacking them.
    if base_code == 0 and (overlay is None or weak):
        return result(ClaimVerdict.NOT_VERIFIED, "tautology: command passes on both base and head",
                      base_code, head_code, "weak" if only_tests else None, overlay_code)
    reason = f"weak contrast: {weak}" if weak else "base-vs-head contrast verified"
    return result(ClaimVerdict.VERIFIED, reason, base_code, head_code, "weak" if weak else "strong", overlay_code)


def _is_test_path(name: str) -> bool:
    path = PurePosixPath(name)
    return (bool(TEST_DIRS.intersection(path.parts[:-1]))
            or any(fnmatchcase(path.name, pattern) for pattern in TEST_NAMES))


def _could_not_run(command: list[str] | str, code: int | None, stdout: str, stderr: str) -> str | None:
    """Why a failed run says nothing about the code under test, or None when its tests ran and failed."""
    text = command if isinstance(command, str) else " ".join(command)
    if code is None:
        return "it timed out"
    if code < 0 or code in (126, 127):
        return f"the command could not run (exit {code})"
    if code != 1 and _PYTEST_COMMAND.search(text):
        return f"pytest ended with exit {code}, not with failed tests"
    if _LOAD_FAILURE.search(stdout) or _LOAD_FAILURE.search(stderr):
        return "a module or import could not be loaded"
    return None


def _passes_on_copy(
    command: list[str] | str, root: Path, files: dict[str, tuple[str, str]], timeout_s: float,
    env_policy: EnvPolicy | None,
) -> bool:
    try:
        with tempfile.TemporaryDirectory(prefix="asw-control-") as scratch:
            _copy_tree(root, files, Path(scratch))
            return _run(command, Path(scratch), timeout_s, env_policy=env_policy)[0] == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _run_head_tests_on_base(
    command: list[str] | str, base_dir: Path, head_dir: Path, timeout_s: float, env_policy: EnvPolicy | None,
) -> tuple[bool, int | None, str | None] | None:
    """Run the command on a scratch copy of base that has head's test files.

    None when no test file differs, else ``(head changes only tests, exit code, why the run proves
    nothing or None)``. Neither checkout is written to.
    """
    only_tests = False
    try:
        # Tracked files only: both checkouts were clean, and parallel replays leave files behind.
        base_files = _list_tree(base_dir, tracked_only=True)
        head_files = _list_tree(head_dir, tracked_only=True)
        changed = {name for name in base_files.keys() | head_files.keys()
                   if base_files.get(name) != head_files.get(name)}
        tests = {name for name in changed if _is_test_path(name)}
        if not tests:
            return None
        only_tests = tests == changed
        applied = {name: head_files[name] for name in tests if name in head_files}
        if any(kind == "link" for kind, _ in applied.values()):  # it could lead back to head's code
            return only_tests, None, "head's changed test files include a symlink"
        with tempfile.TemporaryDirectory(prefix="asw-overlay-") as scratch:
            clean = Path(scratch)
            _copy_tree(base_dir, base_files, clean)
            for name in tests - applied.keys():  # deletions first, so a file can become a directory
                _clear_for(clean, name)
            _copy_tree(head_dir, applied, clean)
            code, stdout, stderr = _run(command, clean, timeout_s, env_policy=env_policy)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return only_tests, None, f"head's tests could not be run on base's code: {type(exc).__name__}: {exc}"
    if code == 0:
        return only_tests, code, None
    if why := _could_not_run(command, code, stdout, stderr):
        return only_tests, code, f"head's tests did not run to a failure on base's code: {why}"
    # The control: a scratch copy also lacks Git history and untracked files, which can fail the command by itself.
    if not only_tests and not _passes_on_copy(command, head_dir, head_files, timeout_s, env_policy):
        return only_tests, code, ("the command also fails on a clean copy of head, "
                                  "so it needs something outside the tracked files")
    return only_tests, code, None


def verify_query_evidence(
    claim_id: str,
    role: str,
    evidence: EvidenceRecord,
    *,
    artifact_path: Path | None = None,
) -> ReplayResult:
    """A query result counts only with a pinned window and a matching artifact snapshot."""

    def result(verdict: ClaimVerdict, reason: str, digest: str | None = None):
        return ReplayResult(
            claim_id, role, verdict, EvidenceMode.ARTIFACT_VERIFIED, None, None, digest, redact_text(reason),
        )

    if command_has_secret(evidence.command or ""):
        return result(ClaimVerdict.NOT_VERIFIED, "evidence command contains sensitive credential material")
    if artifact_path is None or not Path(artifact_path).is_file():
        return result(ClaimVerdict.NOT_VERIFIED, "artifact file is missing")
    digest = hashlib.sha256(Path(artifact_path).read_bytes()).hexdigest()
    ok, reason = validate_evidence(evidence, ClaimVerdict.VERIFIED)  # the rule G4, status and audit apply
    if not ok:
        return result(ClaimVerdict.NOT_VERIFIED, str(reason), digest)
    if digest != evidence.artifact_hash.lower():
        return result(ClaimVerdict.NOT_VERIFIED, "artifact hash does not match", digest)
    return result(ClaimVerdict.VERIFIED, "pinned window and artifact hash verified", digest)


def replay_claims_parallel(
    tasks: list[dict[str, Any]],
    *,
    max_workers: int = 4,
    env_policy: EnvPolicy | None = None,
) -> list[ReplayResult]:
    """Run tasks concurrently; results come back in input order.

    A task holds the keyword arguments of ``verify_query_evidence`` (when it has
    ``evidence``) or of ``replay_code_evidence``.
    """

    # Refuse every dirty checkout before any replay command starts.
    for task in tasks:
        if "evidence" in task:
            continue
        for side, key in (("base", "base_dir"), ("head", "head_dir")):
            directory = task.get(key)
            if directory is not None and (reason := _dirty_checkout_reason(side, Path(directory))):
                return [
                    ReplayResult(
                        str(item.get("claim_id", "")), str(item.get("role", "")), ClaimVerdict.NOT_VERIFIED,
                        EvidenceMode.ARTIFACT_VERIFIED if "evidence" in item else EvidenceMode.REPLAY_VERIFIED,
                        None, None, None, redact_text(reason),
                    )
                    for item in tasks
                ]

    def one(task: dict[str, Any]) -> ReplayResult:
        query = "evidence" in task
        try:
            if query:
                return verify_query_evidence(**task)
            kw = task if "env_policy" in task or env_policy is None else {**task, "env_policy": env_policy}
            return replay_code_evidence(**kw)
        except Exception as exc:  # one bad task must not hide the other results
            mode = EvidenceMode.ARTIFACT_VERIFIED if query else EvidenceMode.REPLAY_VERIFIED
            return ReplayResult(
                str(task.get("claim_id", "")), str(task.get("role", "")), ClaimVerdict.INCONCLUSIVE,
                mode, None, None, None, redact_text(f"replay error: {type(exc).__name__}: {exc}"),
            )

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(copy_context().run, one, task) for task in tasks]
        return [future.result() for future in futures]


# --- I3: held-out bundle ----------------------------------------------------


def _inside(path: Path, parent: Path) -> bool:
    path, parent = path.resolve(), parent.resolve()
    return path == parent or parent in path.parents


def _write_member(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as stream:
        stream.write(data)
    path.chmod(0o444)


def lock_held_out_bundle(source_paths: list[Path], bundle_dir: Path, *, repo_root: Path) -> dict[str, Any]:
    """Copy held-out files outside the repo, hash them, and make the bundle read-only. Returns the manifest."""
    return publish_held_out_bundle(source_paths, bundle_dir, repo_root=repo_root)[0]


def publish_held_out_bundle(
    source_paths: list[Path], bundle_dir: Path, *, repo_root: Path,
) -> tuple[dict[str, Any], str, OwnedDirectory]:
    """``(manifest, its digest, the directory to discard if the bundle is not used after all)``.

    The bundle is built and checked in a private staging directory, then renamed into place: it is complete
    the moment it exists, and an existing bundle is never written to.
    """
    root, bundle = Path(repo_root).resolve(), Path(bundle_dir)
    bundle = bundle.parent.resolve() / bundle.name
    if bundle.is_symlink():
        raise ValueError(f"Bundle path is a symlink: {bundle}")
    if bundle == root or root in bundle.parents:
        raise ValueError("The held-out bundle must live outside the repository")
    if bundle.exists() and any(bundle.iterdir()):
        raise ValueError(f"Bundle directory is not empty: {bundle}")

    files: dict[str, Path] = {}
    for source in source_paths:
        source = Path(source) if Path(source).is_absolute() else root / source
        for path in sorted(source.rglob("*")) if source.is_dir() else [source]:
            if NOISE_DIRS.intersection(path.parts) or path.suffix == ".pyc":
                continue
            if path.is_symlink() or not _inside(path, root):
                raise ValueError(f"Held-out source must be a regular file inside the repo: {path}")
            if path.is_file():
                files[path.resolve().relative_to(root).as_posix()] = path
    if not files:
        raise ValueError("No held-out files to lock")

    with staged_directory(bundle) as staging:
        hashes = {}
        for relative, path in sorted(files.items()):
            data = path.read_bytes()
            _write_member(staging / "files" / relative, data)
            hashes[relative] = hashlib.sha256(data).hexdigest()
        manifest = {"files": hashes}
        encoded = json.dumps(manifest, sort_keys=True, indent=1).encode("utf-8")
        _write_member(staging / "manifest.json", encoded)
        for directory, _, _ in os.walk(staging, topdown=False):
            os.chmod(directory, 0o555)
        digest = bundle_digest(staging)  # read back: what is published is what was hashed
        if digest != hashlib.sha256(encoded).hexdigest():
            raise ValueError("The held-out bundle changed while it was written")
        return manifest, digest, publish(staging, bundle)


_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _open_regular_file(
    name: Path | str, dir_fd: int | None = None, *, single_link: bool = False
) -> tuple[BinaryIO, int]:
    stream = os.fdopen(os.open(name, _READ, dir_fd=dir_fd), "rb")
    try:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"not a regular file: {name}")
        if single_link and info.st_nlink != 1:
            raise ValueError(f"not a regular single-link file: {name}")
        return stream, info.st_mode
    except BaseException:
        stream.close()
        raise


def _load_bundle(bundle_dir: Path) -> tuple[list[str], dict[str, bytes], str | None]:
    """``(problems, {relative path: the bytes that were hashed}, manifest digest)``."""
    try:
        fd = os.open(bundle_dir, _READ | os.O_DIRECTORY)
    except OSError as exc:
        return [f"bundle unreadable: {exc}"], {}, None
    try:
        return _load_bundle_at(fd)
    finally:
        os.close(fd)


def _load_bundle_at(fd: int) -> tuple[list[str], dict[str, bytes], str | None]:
    try:
        stream, _ = _open_regular_file("manifest.json", fd, single_link=True)
        with stream:
            raw = stream.read()
        expected = json.loads(raw)["files"]
        if not isinstance(expected, dict) or not expected:
            raise ValueError("manifest lists no files")
        for relative in expected:
            parts = PurePosixPath(relative).parts
            if PurePosixPath(relative).is_absolute() or ".." in parts or not parts:
                raise ValueError(f"unsafe path in manifest: {relative}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"manifest unreadable: {exc}"], {}, None

    problems, contents, found = [], {}, set()
    def walk(directory: PurePosixPath, child_fd: int) -> None:
        for name in os.listdir(child_fd):
            path = directory / name
            relative = path.as_posix()
            try:
                info = os.stat(name, dir_fd=child_fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    problems.append(f"symlink: {relative}")
                elif stat.S_ISDIR(info.st_mode):
                    nested = os.open(name, _READ | os.O_DIRECTORY, dir_fd=child_fd)
                    try:
                        walk(path, nested)
                    finally:
                        os.close(nested)
                else:
                    found.add(relative)
                    if relative not in expected:
                        problems.append(f"extra: {relative}")
                        continue
                    stream, _ = _open_regular_file(name, child_fd, single_link=True)
                    with stream:
                        contents[relative] = stream.read()
                    if hashlib.sha256(contents[relative]).hexdigest() != expected[relative]:
                        problems.append(f"modified: {relative}")
            except (OSError, ValueError) as exc:
                problems.append(f"unreadable: {relative}: {exc}")

    try:
        files = os.open("files", _READ | os.O_DIRECTORY, dir_fd=fd)
        try:
            walk(PurePosixPath(), files)
        finally:
            os.close(files)
    except (OSError, RecursionError) as exc:
        problems.append(f"bundle files unreadable: {exc}")
    problems += [f"missing: {relative}" for relative in set(expected) - found]
    return sorted(problems), contents, hashlib.sha256(raw).hexdigest()


def verify_held_out_manifest(
    bundle_dir: Path, expected_manifest_sha256: str | None = None
) -> tuple[bool, list[str]]:
    """Check the files against the manifest, and the manifest against a pin if given.

    Without a pin the manifest only vouches for itself: whoever can rewrite the files
    can also rewrite it.
    """
    problems, _, digest = _load_bundle(bundle_dir)
    if expected_manifest_sha256 is not None and digest != expected_manifest_sha256:
        problems = [*problems, PIN_MISMATCH]
    return not problems, problems


def bundle_digest(bundle_dir: Path) -> str:
    """SHA-256 of an intact bundle's manifest, to pin the bundle to a mission."""
    problems, _, digest = _load_bundle(bundle_dir)
    if problems:
        raise ValueError(f"Held-out bundle is not intact: {'; '.join(problems)}")
    return digest


# --- I3 + I5: clean-base G3 -------------------------------------------------


def _git_env() -> dict[str, str]:
    return {k: v for k, v in git_helper_env().items() if not k.startswith("GIT_") or k == "GIT_CEILING_DIRECTORIES"}


def _inside_repository(directory: Path) -> bool:
    try:
        done = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout.strip())


def git_head(directory: Path) -> str | None:
    """The commit checked out in ``directory`` (or its enclosing repository); uncommitted changes are not captured."""
    path = Path(directory)
    if not path.is_dir():
        return None
    try:
        done = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=30, env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def _status_porcelain(directory: Path, *, include_untracked: bool = True) -> str | None:
    """Git status ignoring ignored files, or None if git fails."""
    path = Path(directory)
    if not path.is_dir():
        return None
    untracked_mode = "--untracked-files=all" if include_untracked else "--untracked-files=no"
    try:
        done = subprocess.run(
            ["git", "-C", str(path), "--no-optional-locks", "-c", "core.fsmonitor=false",
             "status", "--porcelain=v1", "-z", untracked_mode],
            capture_output=True, text=True, timeout=30, env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


DIRTY_REFUSAL = "dirty checkout: "
_OWN_UNTRACKED_VAR: ContextVar[tuple[threading.Lock, dict[Path, set[str]]] | None] = ContextVar(
    "_OWN_UNTRACKED_VAR", default=None,
)


@contextmanager
def track_own_untracked() -> Iterable[dict[Path, set[str]]]:
    """Collect untracked files each replay command creates inside its own checkout."""
    lock = threading.Lock()
    recorded: dict[Path, set[str]] = {}
    token = _OWN_UNTRACKED_VAR.set((lock, recorded))
    try:
        yield recorded
    finally:
        _OWN_UNTRACKED_VAR.reset(token)


def _record_own_untracked(directory: Path, paths: Iterable[str]) -> None:
    tracker = _OWN_UNTRACKED_VAR.get()
    if tracker is None:
        return
    names = set(paths)
    if not names:
        return
    lock, recorded = tracker
    key = Path(directory).resolve()
    with lock:
        recorded.setdefault(key, set()).update(names)


def _format_paths(paths: list[str]) -> str:
    shown, more = paths[:5], len(paths) - 5
    return ", ".join(shown) + (f" (and {more} more)" if more > 0 else "")


def _porcelain_paths(status: str, *, untracked_only: bool = False) -> list[str]:
    """Changed paths from ``git status --porcelain=v1 -z``; asw's own untracked ledger is ignored."""
    parts = status.split("\0")
    paths: list[str] = []
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if not entry or len(entry) < 4:
            continue
        code, name = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            index += 1  # the original path of a rename or copy follows
        if code == "??":
            if name == ".agent-swarm" or name.startswith(".agent-swarm/"):
                continue
        elif untracked_only:
            continue
        paths.append(name)
    return paths


def _filtered_porcelain(status: str | None, ignore_untracked: Iterable[str] = ()) -> str | None:
    """Keep porcelain status entries except asw's own ledger and allowed untracked paths."""
    if status is None:
        return None
    ignored = set(ignore_untracked)
    parts = status.split("\0")
    kept: list[str] = []
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if not entry or len(entry) < 4:
            continue
        code, name = entry[:2], entry[3:]
        if code == "??" and (
            name == ".agent-swarm" or name.startswith(".agent-swarm/") or name in ignored
        ):
            continue
        kept.append(entry)
        if ("R" in code or "C" in code) and index < len(parts):
            kept.append(parts[index])
            index += 1
    return "\0".join(kept)


def _untracked_paths(directory: Path) -> set[str] | None:
    status = _status_porcelain(directory, include_untracked=True)
    if status is None:
        return None
    return set(_porcelain_paths(status, untracked_only=True))


def _hidden_edit_paths(directory: Path) -> tuple[list[str], list[str]] | None:
    """``(assume_unchanged, skip_worktree_on_disk)`` from ``git ls-files -v -z``, or None on failure."""
    path = Path(directory)
    if not path.is_dir():
        return None
    env = _git_env()
    toplevel = path
    cmd = ["git", "-C", str(path), "-c", "core.fsmonitor=false", "ls-files", "-v", "-z"]
    try:
        if not (path / ".git").exists():
            top = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=30, env=env,
            )
            if top.returncode != 0 or not top.stdout.strip():
                return None
            toplevel = Path(top.stdout.strip())
            cmd.append("--full-name")
        done = subprocess.run(cmd, capture_output=True, timeout=30, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    assume_unchanged: list[str] = []
    skip_worktree: list[str] = []
    for entry in done.stdout.split(b"\0"):
        if len(entry) < 3 or entry[1:2] != b" ":
            continue
        tag = chr(entry[0])
        name = os.fsdecode(entry[2:])
        if tag.islower():
            assume_unchanged.append(name)
        elif tag == "S" and os.path.lexists(toplevel / name):
            skip_worktree.append(name)
    return assume_unchanged, skip_worktree


def _hidden_edit_reason(side: str, directory: Path, assume_unchanged: list[str], skip_worktree: list[str]) -> str:
    reasons = []
    if assume_unchanged:
        reasons.append(f"assume-unchanged ({_format_paths(assume_unchanged)})")
    if skip_worktree:
        reasons.append(f"skip-worktree on disk ({_format_paths(skip_worktree)})")
    return (f"{DIRTY_REFUSAL}{side} checkout {directory} has hidden-edit index flags: "
            f"{'; '.join(reasons)}. Clear them with git update-index "
            f"--no-assume-unchanged / --no-skip-worktree before replaying.")


def _dirty_checkout_reason(side: str, directory: Path) -> str | None:
    """Why ``directory`` cannot be replayed (Git checkout only), or None when it is clean."""
    path = Path(directory)
    if not _inside_repository(path):
        if (path / ".git").exists():
            return f"{DIRTY_REFUSAL}git status failed for {side} checkout {path}"
        return None
    hidden = _hidden_edit_paths(path)
    if hidden is None:
        return f"{DIRTY_REFUSAL}git ls-files failed for {side} checkout {path}"
    if hidden[0] or hidden[1]:
        return _hidden_edit_reason(side, path, hidden[0], hidden[1])
    status = _status_porcelain(path, include_untracked=True)
    if status is None:
        return f"{DIRTY_REFUSAL}git status failed for {side} checkout {path}"
    paths = _porcelain_paths(status)
    if not paths:
        return None
    return (f"{DIRTY_REFUSAL}{side} checkout {path} has uncommitted or untracked changes: "
            f"{_format_paths(paths)}. Commit or remove them before replaying.")


def worktree_fingerprint(
    directory: Path,
    *,
    ignore_untracked: Iterable[str] = (),
) -> tuple[str | None, str | None, str | None, tuple[tuple[str, ...], tuple[str, ...]] | None] | None:
    """``(head_sha, status_porcelain, diff_head_sha256, hidden_flags)`` for detecting drift even without a HEAD move."""
    path = Path(directory)
    if not path.is_dir():
        return None
    head = git_head(path)
    hidden_raw = _hidden_edit_paths(path)
    hidden = (tuple(hidden_raw[0]), tuple(hidden_raw[1])) if hidden_raw is not None else None
    status = _filtered_porcelain(_status_porcelain(path, include_untracked=True), ignore_untracked)
    diff_hash: str | None = None
    if head is not None and status is not None:
        try:
            done = subprocess.run(
                ["git", "-C", str(path), "-c", "core.fsmonitor=false",
                 "diff", "--binary", "HEAD"],
                capture_output=True, timeout=60, env=_git_env(),
            )
            if done.returncode == 0:
                diff_hash = hashlib.sha256(done.stdout).hexdigest()
        except (OSError, subprocess.SubprocessError):
            diff_hash = None
    return (head, status, diff_hash, hidden)


def restore_command(directory: Path, sha: str) -> str:
    quoted = shlex.quote(str(directory))
    return (
        f"git -C {quoted} checkout --force --detach {shlex.quote(sha)} "
        f"&& git -C {quoted} reset --hard {shlex.quote(sha)} "
        f"&& git -C {quoted} clean -ffd"
    )


def verify_base_worktree(base_dir: Path, base_sha: str, *, managed: bool) -> tuple[bool, bool, str]:
    """Ensure ``base_dir`` has HEAD at ``base_sha`` and no tracked/index changes (leaving ignored files alone).

    Restores only when ``managed`` is True. Leftover untracked files in a managed base are cleaned
    quietly without reporting ``restored=True``. Returns ``(ok, restored, message)``.
    """
    path = Path(base_dir)
    if not path.is_dir():
        return False, False, f"Base worktree does not exist: {path}"
    head = git_head(path)
    tracked_status = _status_porcelain(path, include_untracked=False)
    cmd = restore_command(path, base_sha)
    if head == base_sha and tracked_status == "":
        hidden = _hidden_edit_paths(path)
        if hidden is None:
            return False, False, f"{DIRTY_REFUSAL}git ls-files failed for base checkout {path}"
        if hidden[0] or hidden[1]:
            return False, False, _hidden_edit_reason("base", path, hidden[0], hidden[1])
        if not managed:
            return True, False, ""
        full_status = _status_porcelain(path, include_untracked=True)
        if full_status == "":
            return True, False, ""
        if full_status is None:
            return (
                False,
                False,
                f"Failed to check managed base worktree {path}; restore it with: {cmd}",
            )
        # Only untracked non-ignored files: clean quietly so they cannot affect a later replay.
        try:
            done = subprocess.run(
                ["git", "-C", str(path), "clean", "-ffd"],
                capture_output=True, text=True, timeout=60, env=_git_env(),
            )
        except (OSError, subprocess.SubprocessError):
            return (
                False,
                False,
                f"Failed to clean managed base worktree {path}; restore it with: {cmd}",
            )
        if done.returncode != 0 or _status_porcelain(path, include_untracked=True) != "":
            return (
                False,
                False,
                f"Failed to clean managed base worktree {path}; restore it with: {cmd}",
            )
        return True, False, ""
    if not managed:
        dirty = _porcelain_paths(tracked_status or "")
        listing = f" has uncommitted changes: {', '.join(dirty[:5])}." if dirty else ""
        return (
            False,
            False,
            f"{DIRTY_REFUSAL}Base worktree {path}{listing} Commit or remove them before replaying; "
            f"restore it with: {cmd}",
        )
    env = _git_env()
    try:
        for git_args in (
            ("checkout", "--force", "--detach", base_sha),
            ("reset", "--hard", base_sha),
            ("clean", "-ffd"),
        ):
            done = subprocess.run(
                ["git", "-C", str(path), *git_args],
                capture_output=True, text=True, timeout=60, env=env,
            )
            if done.returncode != 0:
                return (
                    False,
                    False,
                    f"Failed to restore managed base worktree {path} to {base_sha[:12]}; restore it with: {cmd}",
                )
    except (OSError, subprocess.SubprocessError):
        return (
            False,
            False,
            f"Failed to restore managed base worktree {path} to {base_sha[:12]}; restore it with: {cmd}",
        )
    if git_head(path) != base_sha or _status_porcelain(path, include_untracked=True) != "":
        return (
            False,
            False,
            f"Managed base worktree {path} is still dirty after restore; restore it with: {cmd}",
        )
    return True, True, f"Restored managed base worktree {path} to {base_sha[:12]}"


def _list_tree(root: Path, *, tracked_only: bool = False) -> dict[str, tuple[str, str]]:
    """``{path: (kind, fingerprint)}``; one listing rule for both base and head."""
    root = Path(root)
    if (root / ".git").exists():
        env = {k: v for k, v in git_helper_env().items() if not k.startswith("GIT_") or k == "GIT_CEILING_DIRECTORIES"}
        output = subprocess.run(
            ["git", "-C", str(root), "-c", "core.fsmonitor=false", "ls-files", "-z",
             *(() if tracked_only else ("-co", "--exclude-standard"))],
            capture_output=True, check=True, timeout=60, env=env,
        ).stdout
        names: Iterable[str] = {os.fsdecode(item) for item in output.split(b"\0") if item}
    else:
        names = set()
        for directory, directories, files in os.walk(root):
            directories[:] = [d for d in directories if d not in NOISE_DIRS]
            links = [d for d in directories if os.path.islink(os.path.join(directory, d))]
            for name in [*files, *links]:
                names.add((Path(directory) / name).relative_to(root).as_posix())

    entries = {}
    for name in names:
        if NOISE_DIRS.intersection(PurePosixPath(name).parts) or name.endswith(".pyc"):
            continue
        path = root / name
        if path.is_symlink():
            entries[name] = ("link", os.readlink(path))
        elif path.is_file():
            entries[name] = ("file", _file_fingerprint(path))
    return entries


def _file_fingerprint(path: Path) -> str:
    stream, mode = _open_regular_file(path)
    with stream:
        executable = "x" if mode & 0o111 else "-"
        return executable + hashlib.sha256(stream.read()).hexdigest()


def _copy_listed_file(source: Path, target: Path, fingerprint: str) -> None:
    stream, mode = _open_regular_file(source)
    with stream, target.open("xb") as out:
        shutil.copyfileobj(stream, out)
    target.chmod(0o755 if mode & 0o111 else 0o644)
    if _file_fingerprint(target) != fingerprint:
        raise ValueError("repository file changed while being copied")


def _clear_for(tree: Path, relative: str) -> Path:
    """Make ``tree/relative`` writable without following any symlink out of ``tree``."""
    current = tree
    for part in PurePosixPath(relative).parts[:-1]:
        current = current / part
        if current.is_symlink() or current.is_file():
            current.unlink()
        current.mkdir(exist_ok=True)
    target = current / PurePosixPath(relative).name
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    return target


def _copy_tree(root: Path, files: dict[str, tuple[str, str]], clean: Path) -> None:
    """Put the listed ``files`` of ``root`` into the scratch tree ``clean``."""
    for name, (kind, fingerprint) in sorted(files.items()):
        target = _clear_for(clean, name)
        if kind == "link":
            os.symlink(fingerprint, target)
        else:
            _copy_listed_file(root / name, target, fingerprint)


def check_held_out_on_base(
    base_dir: Path | None,
    bundle_dir: Path,
    command: list[str] | None,
    *,
    timeout_s: float,
    env_policy: EnvPolicy | None = None,
) -> dict[str, Any]:
    """Whether the test command fails on base plus the held-out bundle, as tests of new work should.

    Workers read the ledger this goes into: a status and an exit code, never a path, a name or output.
    """
    if (base_dir is None or not Path(base_dir).is_dir() or not command
            or command_has_secret(command) or unusable_command(" ".join(command))):
        return {"status": "not_run", "exit_code": None}
    base = Path(base_dir)
    reset_replay_cancel()
    try:
        problems, held_out, _ = _load_bundle(bundle_dir)
        if problems:
            raise ValueError("bundle not intact")
        with tempfile.TemporaryDirectory(prefix="asw-g3-") as scratch:
            clean = Path(scratch)
            _copy_tree(base, _list_tree(base), clean)
            for name, data in sorted(held_out.items()):
                _clear_for(clean, name).write_bytes(data)
            try:
                code, stdout, stderr = _run(command, clean, timeout_s, env_policy=env_policy)
            except OSError:
                return {"status": "inconclusive", "exit_code": None}
    except (OSError, ValueError, subprocess.SubprocessError):
        # `from None`: the cause could name a held-out file.
        raise ValueError("The held-out base check could not prepare its scratch copy") from None
    if code == 0:
        return {"status": "passes_on_base", "exit_code": code}
    status = "inconclusive" if _could_not_run(command, code, stdout, stderr) else "fails_on_base"
    return {"status": status, "exit_code": code}


def _allowed_paths(
    prefixes: tuple[str, ...], *trees: dict[str, tuple[str, str]]
) -> Callable[[str], bool]:
    """Classify each allowed entry from the trees and return whether a changed path is admitted.

    A regular file in either tree that is a directory in neither admits exactly that path. Any
    other entry is a directory and admits only paths under it, never the bare path. An entry that
    is a file in one tree and a directory in the other admits nothing, not even through another
    entry, so turning a file into a directory or back is always tampering.
    """
    files, directories, blocked = set(), [], []
    for entry in {prefix.rstrip("/") for prefix in prefixes}:
        under = entry + "/"
        is_file = any(tree.get(entry, ("",))[0] == "file" for tree in trees)
        is_directory = any(name.startswith(under) for tree in trees for name in tree)
        if is_file and is_directory:
            blocked.append(entry)
        elif is_file:
            files.add(entry)
        else:
            directories.append(under)

    def admitted(name: str) -> bool:
        if any(name == entry or name.startswith(entry + "/") for entry in blocked):
            return False
        return name in files or name.startswith(tuple(directories))

    return admitted


def is_protected_path(
    name: str,
    before: tuple[str, str] | None = None,
    after: tuple[str, str] | None = None,
) -> bool:
    """True for runner configs, ``.pth`` files, and symlinks that allowed prefixes cannot clear."""
    return (
        # casefold: the default macOS filesystem ignores case, and so does the import of these
        PurePosixPath(name).name.casefold() in RUNNER_FILES
        or name.casefold().endswith(".pth")
        or (before is not None and before[0] == "link")
        or (after is not None and after[0] == "link")
    )


def run_clean_base_g3(
    base_repo: Path,
    head_repo: Path,
    held_out_bundle: Path | None,
    test_command: list[str],
    *,
    g1_result: dict[str, Any] | None = None,
    allowed_diff_prefixes: tuple[str, ...] = ("src/",),
    timeout_s: float = 120.0,
    expected_manifest_sha256: str | None = None,
    env_policy: EnvPolicy | None = None,
) -> dict[str, Any]:
    """Run the held-out tests on base + the allowed part of head's diff + the bundle.

    With no bundle (``held_out_bundle`` None) the test command still runs on base + the allowed
    part of head's diff, so a configured command is never skipped. ``expected_manifest_sha256`` is
    the digest pinned before any worker ran.
    """
    shas: dict[str, str | None] = {}
    bundled = held_out_bundle is not None
    tests = "held-out tests" if bundled else "G3 tests"

    def refused(reason: str, *, manifest_ok: bool | None = None) -> dict[str, Any]:
        verdict = {"passed": False, "reason": redact_text(reason), "tamper_detected": [], "exit_code": None, **shas}
        return verdict if manifest_ok is None or not bundled else {**verdict, "manifest_ok": manifest_ok}

    # Also for a command recorded by an earlier version: it is never run.
    if command_has_secret(test_command):
        return refused("the G3 command contains credential material")
    if reason := unusable_command(" ".join(test_command)):
        return refused(f"the G3 command cannot be used: {reason}")
    if g1_result is not None and not g1_result.get("passed", False):
        return refused("G1 must pass before G3")
    base, head = Path(base_repo), Path(head_repo)
    bundle = Path(held_out_bundle) if held_out_bundle is not None else None
    if not (base.is_dir() and head.is_dir()):
        return refused("base or head repository does not exist")
    shas.update(base_sha=git_head(base), head_sha=git_head(head))
    if base.resolve() == head.resolve():
        return refused("base and head are the same directory")
    if bundle is not None and _inside(bundle, head):
        return refused("held-out bundle is inside the head repository")
    prefixes = tuple(prefix.rstrip("/") + "/" for prefix in allowed_diff_prefixes)
    if any(prefix in ("/", "./", "../") for prefix in prefixes):
        raise ValueError(f"Unsafe allowed_diff_prefixes: {allowed_diff_prefixes}")
    problems, held_out, digest = _load_bundle(bundle) if bundle is not None else ([], {}, None)
    if expected_manifest_sha256 is not None and digest != expected_manifest_sha256:
        return {**refused(PIN_MISMATCH, manifest_ok=False), "manifest_sha256": digest}
    if problems:
        return refused(f"held-out bundle invalid: {'; '.join(problems)}", manifest_ok=False)

    try:
        base_files, head_files = _list_tree(base), _list_tree(head)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return refused(f"cannot list repository files: {exc}", manifest_ok=True)

    with tempfile.TemporaryDirectory(prefix="asw-g3-") as scratch:
        clean = Path(scratch)
        try:
            _copy_tree(base, base_files, clean)
        except (OSError, ValueError) as exc:
            return refused(f"cannot copy listed base files: {exc}", manifest_ok=True)

        admitted = _allowed_paths(prefixes, base_files, head_files)
        tampered, protected, apply, delete = [], [], [], []
        for name in sorted(set(base_files) | set(head_files)):
            before, after = base_files.get(name), head_files.get(name)
            if before == after:
                continue
            is_protected = is_protected_path(name, before, after)
            if not admitted(name) or is_protected:
                tampered.append(name)
                if is_protected:
                    protected.append(name)
            elif after is None:
                delete.append(name)
            else:
                apply.append(name)
        for name in delete:  # deletions first, so a file can become a directory
            _clear_for(clean, name)
        try:
            for name in apply:
                target = _clear_for(clean, name)
                _copy_listed_file(head / name, target, head_files[name][1])
            if (_list_tree(base) != base_files or _list_tree(head) != head_files
                    or git_head(base) != shas["base_sha"] or git_head(head) != shas["head_sha"]):
                return refused("base or head changed while preparing G3", manifest_ok=True)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return refused(f"cannot verify copied repository files: {exc}", manifest_ok=True)
        for name, data in sorted(held_out.items()):
            _clear_for(clean, name).write_bytes(data)

        try:
            code, stdout, stderr = _run(test_command, clean, timeout_s, env_policy=env_policy)
        except OSError as exc:
            return {**refused(f"test command could not start: {exc}", manifest_ok=True),
                    "tamper_detected": tampered, "protected_paths": protected}

    if code is None:
        reason = f"{tests} timed out"
    elif code != 0:
        reason = f"{tests} failed with exit {code}"
    else:
        reason = "tampering outside the allowed paths" if tampered else f"{tests} passed"
    manifest = {"manifest_ok": True, "manifest_sha256": digest} if bundled else {"held_out_bundle": None}
    return {
        "passed": code == 0 and not tampered,
        "exit_code": code,
        "reason": reason,
        "tamper_detected": tampered,
        "protected_paths": protected,
        "stdout_tail": stdout,
        "stderr_tail": stderr,
        **manifest,
        **shas,
    }


# --- gates ------------------------------------------------------------------


def evaluate_all_gates(
    state: MissionState,
    *,
    g1_result: dict[str, Any] | None = None,
    g3_result: dict[str, Any] | None = None,
    replayed: set[str] | None = None,
) -> dict[str, Any]:
    open_claims = inconclusive_claims(state)
    unfilled = unfilled_checklist(state)
    if g3_result is None:
        g3 = {"passed": True, "status": "NOT_CONFIGURED"}
    else:
        passed = bool(g3_result.get("passed"))
        g3 = {"status": "PASS" if passed else "FAIL", **g3_result, "passed": passed}
    return {
        "G1": g1_result if g1_result is not None else check_g1_liveness(state),
        "G2": {
            "passed": not open_claims and not unfilled,
            "inconclusive_claims": open_claims,
            "unfilled_checklist": unfilled,
        },
        "G3": g3,
        "G4": evaluate_g4_evidence(state, replayed=replayed),
    }
