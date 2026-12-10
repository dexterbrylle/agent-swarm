"""Zero-LLM evidence replay, clean-base held-out G3, and gates G1-G4 (stdlib only).

Everything here that runs a command runs it unsandboxed. G3 isolates *files* (a clean
base tree, immutable held-out tests, a scrubbed environment); it does not contain code
under test, which could still fake success by exiting 0 on import.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from asw.schema import ClaimVerdict, EventType, EvidenceMode, EvidenceRecord, LedgerEvent, MissionState
from asw.spawn import check_g1_liveness, is_group_alive
from asw.store import claim_key, inconclusive_claims, unfilled_checklist

TAIL_CHARS = 4000
SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
NOISE_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".venv"})
# Files that configure the runner or run at interpreter start, wherever they sit.
RUNNER_FILES = frozenset(
    {"conftest.py", "pytest.py", "pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg",
     "sitecustomize.py", "usercustomize.py"}
)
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


# --- running commands -------------------------------------------------------


def _clean_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in SCRUBBED_ENV}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run(command: list[str] | str, cwd: Path, timeout_s: float) -> tuple[int | None, str, str]:
    """``(exit code or None on timeout, stdout tail, stderr tail)``; no process survives."""

    def tail(stream: Any) -> str:
        stream.seek(max(0, stream.seek(0, os.SEEK_END) - TAIL_CHARS))
        return stream.read().decode("utf-8", errors="replace")

    # Files, not pipes: a leftover grandchild holding a pipe would block the read.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            command, shell=isinstance(command, str), cwd=cwd, env=_clean_env(),
            stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True,
        )
        try:
            code: int | None = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            if proc.returncode is None or is_group_alive(proc.pid):
                try:  # our own new session, so this reaches the shell and everything under it
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
        return code, tail(out), tail(err)


# --- I6: evidence replay ----------------------------------------------------


def replay_code_evidence(
    claim_id: str,
    role: str,
    command: list[str] | str,
    *,
    base_dir: Path,
    head_dir: Path,
    timeout_s: float = 60.0,
) -> ReplayResult:
    """VERIFIED only when the command fails on base and passes on head."""

    def result(verdict: ClaimVerdict, reason: str, base: int | None = None, head: int | None = None):
        return ReplayResult(claim_id, role, verdict, EvidenceMode.REPLAY_VERIFIED, base, head, None, reason)

    if not (command and (command.strip() if isinstance(command, str) else True)):
        return result(ClaimVerdict.NOT_VERIFIED, "empty command")
    base_dir, head_dir = Path(base_dir), Path(head_dir)
    # A missing directory must not look like "fails on base".
    if not (base_dir.is_dir() and head_dir.is_dir()):
        return result(ClaimVerdict.INCONCLUSIVE, "base or head directory does not exist")
    if base_dir.resolve() == head_dir.resolve():
        return result(ClaimVerdict.NOT_VERIFIED, "base and head are the same directory")
    try:
        base_code = _run(command, base_dir, timeout_s)[0]
        head_code = _run(command, head_dir, timeout_s)[0]
    except OSError as exc:
        return result(ClaimVerdict.INCONCLUSIVE, f"command could not start: {exc}")
    if base_code is None or head_code is None:
        side = "base" if base_code is None else "head"
        return result(ClaimVerdict.INCONCLUSIVE, f"{side} command timed out", base_code, head_code)
    if head_code != 0:
        return result(ClaimVerdict.NOT_VERIFIED, f"head command failed with exit {head_code}",
                      base_code, head_code)
    if base_code == 0:
        return result(ClaimVerdict.NOT_VERIFIED, "tautology: command passes on both base and head",
                      base_code, head_code)
    return result(ClaimVerdict.VERIFIED, "base-vs-head contrast verified", base_code, head_code)


def _instant(value: str) -> datetime:
    """An absolute ISO-8601 instant: date, time, and UTC offset. Rolling forms fail."""
    if not isinstance(value, str) or "T" not in value:
        raise ValueError(f"not an absolute ISO-8601 instant: {value!r}")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.tzinfo is None:
        raise ValueError(f"instant has no UTC offset: {value!r}")
    return parsed


def verify_query_evidence(
    claim_id: str,
    role: str,
    evidence: EvidenceRecord,
    *,
    artifact_path: Path | None = None,
) -> ReplayResult:
    """A query result counts only with a pinned window and a matching artifact snapshot."""

    def result(verdict: ClaimVerdict, reason: str, digest: str | None = None):
        return ReplayResult(claim_id, role, verdict, EvidenceMode.ARTIFACT_VERIFIED, None, None, digest, reason)

    if not evidence.time_window or len(evidence.time_window) != 2:
        return result(ClaimVerdict.NOT_VERIFIED, "missing pinned time window")
    try:
        start, end = (_instant(value) for value in evidence.time_window)
    except ValueError as exc:
        return result(ClaimVerdict.NOT_VERIFIED, f"time window is not pinned: {exc}")
    if start >= end:
        return result(ClaimVerdict.NOT_VERIFIED, "time window start is not before its end")
    if artifact_path is None or not Path(artifact_path).is_file():
        return result(ClaimVerdict.NOT_VERIFIED, "artifact file is missing")
    digest = hashlib.sha256(Path(artifact_path).read_bytes()).hexdigest()
    if not evidence.artifact_hash or digest != evidence.artifact_hash.lower():
        return result(ClaimVerdict.NOT_VERIFIED, "artifact hash does not match", digest)
    return result(ClaimVerdict.VERIFIED, "pinned window and artifact hash verified", digest)


def replay_claims_parallel(tasks: list[dict[str, Any]], *, max_workers: int = 4) -> list[ReplayResult]:
    """Run tasks concurrently; results come back in input order.

    A task holds the keyword arguments of ``verify_query_evidence`` (when it has
    ``evidence``) or of ``replay_code_evidence``.
    """

    def one(task: dict[str, Any]) -> ReplayResult:
        query = "evidence" in task
        try:
            return (verify_query_evidence if query else replay_code_evidence)(**task)
        except Exception as exc:  # one bad task must not hide the other results
            mode = EvidenceMode.ARTIFACT_VERIFIED if query else EvidenceMode.REPLAY_VERIFIED
            return ReplayResult(
                str(task.get("claim_id", "")), str(task.get("role", "")), ClaimVerdict.INCONCLUSIVE,
                mode, None, None, None, f"replay error: {type(exc).__name__}: {exc}",
            )

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return list(pool.map(one, tasks))


# --- I3: held-out bundle ----------------------------------------------------


def _inside(path: Path, parent: Path) -> bool:
    path, parent = path.resolve(), parent.resolve()
    return path == parent or parent in path.parents


def lock_held_out_bundle(source_paths: list[Path], bundle_dir: Path, *, repo_root: Path) -> dict[str, Any]:
    """Copy held-out files outside the repo, hash them, and make the bundle read-only."""
    root, bundle = Path(repo_root).resolve(), Path(bundle_dir).resolve()
    if _inside(bundle, root):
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

    hashes = {}
    for relative, path in sorted(files.items()):
        data = path.read_bytes()
        target = bundle / "files" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        hashes[relative] = hashlib.sha256(data).hexdigest()
    manifest = {"files": hashes}
    (bundle / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=1), encoding="utf-8")

    for directory, _, names in os.walk(bundle, topdown=False):
        for name in names:
            os.chmod(Path(directory) / name, 0o444)
        os.chmod(directory, 0o555)
    return manifest


def _load_bundle(bundle_dir: Path) -> tuple[list[str], dict[str, bytes], str | None]:
    """``(problems, {relative path: the bytes that were hashed}, manifest digest)``."""
    bundle = Path(bundle_dir)
    try:
        raw = (bundle / "manifest.json").read_bytes()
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
    root = bundle / "files"
    for directory, directories, names in os.walk(root):
        for name in [*directories, *names]:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                problems.append(f"symlink: {relative}")
            elif path.is_file():
                found.add(relative)
                if relative not in expected:
                    problems.append(f"extra: {relative}")
                    continue
                contents[relative] = path.read_bytes()
                if hashlib.sha256(contents[relative]).hexdigest() != expected[relative]:
                    problems.append(f"modified: {relative}")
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


def git_head(directory: Path) -> str | None:
    """The commit checked out in ``directory``; uncommitted changes are not captured."""
    if not (Path(directory) / ".git").exists():
        return None
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        done = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=30, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _list_tree(root: Path) -> dict[str, tuple[str, str]]:
    """``{path: (kind, fingerprint)}``; one listing rule for both base and head."""
    root = Path(root)
    if (root / ".git").exists():
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        output = subprocess.run(
            ["git", "-C", str(root), "-c", "core.fsmonitor=false", "ls-files", "-z", "-co",
             "--exclude-standard"],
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
            executable = "x" if path.stat().st_mode & 0o111 else "-"
            entries[name] = ("file", executable + hashlib.sha256(path.read_bytes()).hexdigest())
    return entries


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


def run_clean_base_g3(
    base_repo: Path,
    head_repo: Path,
    held_out_bundle: Path,
    test_command: list[str],
    *,
    g1_result: dict[str, Any] | None = None,
    allowed_diff_prefixes: tuple[str, ...] = ("src/",),
    timeout_s: float = 120.0,
    expected_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    """Run the held-out tests on base + the allowed part of head's diff + the bundle.

    ``expected_manifest_sha256`` is the digest pinned before any worker ran.
    """
    shas: dict[str, str | None] = {}

    def refused(reason: str, *, manifest_ok: bool | None = None) -> dict[str, Any]:
        verdict = {"passed": False, "reason": reason, "tamper_detected": [], "exit_code": None, **shas}
        return verdict if manifest_ok is None else {**verdict, "manifest_ok": manifest_ok}

    if g1_result is not None and not g1_result.get("passed", False):
        return refused("G1 must pass before G3")
    base, head, bundle = Path(base_repo), Path(head_repo), Path(held_out_bundle)
    if not (base.is_dir() and head.is_dir()):
        return refused("base or head repository does not exist")
    shas.update(base_sha=git_head(base), head_sha=git_head(head))
    if base.resolve() == head.resolve():
        return refused("base and head are the same directory")
    if _inside(bundle, head):
        return refused("held-out bundle is inside the head repository")
    prefixes = tuple(prefix.rstrip("/") + "/" for prefix in allowed_diff_prefixes)
    if any(prefix in ("/", "./", "../") for prefix in prefixes):
        raise ValueError(f"Unsafe allowed_diff_prefixes: {allowed_diff_prefixes}")
    problems, held_out, digest = _load_bundle(bundle)
    if expected_manifest_sha256 is not None and digest != expected_manifest_sha256:
        return {**refused(PIN_MISMATCH, manifest_ok=False), "manifest_sha256": digest}
    if problems:
        return refused(f"held-out bundle invalid: {'; '.join(problems)}", manifest_ok=False)

    try:
        base_files, head_files = _list_tree(base), _list_tree(head)
    except (OSError, subprocess.SubprocessError) as exc:
        return refused(f"cannot list repository files: {exc}", manifest_ok=True)

    with tempfile.TemporaryDirectory(prefix="asw-g3-") as scratch:
        clean = Path(scratch)
        for name, (kind, fingerprint) in sorted(base_files.items()):
            target = _clear_for(clean, name)
            if kind == "link":
                os.symlink(fingerprint, target)
            else:
                shutil.copyfile(base / name, target)
                target.chmod(0o755 if fingerprint.startswith("x") else 0o644)

        admitted = _allowed_paths(prefixes, base_files, head_files)
        tampered, apply, delete = [], [], []
        for name in sorted(set(base_files) | set(head_files)):
            before, after = base_files.get(name), head_files.get(name)
            if before == after:
                continue
            if (
                not admitted(name)
                # casefold: the default macOS filesystem ignores case, and so does the import of these
                or PurePosixPath(name).name.casefold() in RUNNER_FILES
                or name.casefold().endswith(".pth")
                or (after is not None and after[0] == "link")
            ):
                tampered.append(name)
            elif after is None:
                delete.append(name)
            else:
                apply.append(name)
        for name in delete:  # deletions first, so a file can become a directory
            _clear_for(clean, name)
        for name in apply:
            target = _clear_for(clean, name)
            shutil.copyfile(head / name, target)
            target.chmod(0o755 if head_files[name][1].startswith("x") else 0o644)
        for name, data in sorted(held_out.items()):
            _clear_for(clean, name).write_bytes(data)

        try:
            code, stdout, stderr = _run(test_command, clean, timeout_s)
        except OSError as exc:
            return {**refused(f"test command could not start: {exc}", manifest_ok=True),
                    "tamper_detected": tampered}

    if code is None:
        reason = "held-out tests timed out"
    elif code != 0:
        reason = f"held-out tests failed with exit {code}"
    else:
        reason = "tampering outside the allowed paths" if tampered else "held-out tests passed"
    return {
        "passed": code == 0 and not tampered,
        "exit_code": code,
        "reason": reason,
        "tamper_detected": tampered,
        "stdout_tail": stdout,
        "stderr_tail": stderr,
        "manifest_ok": True,
        "manifest_sha256": digest,
        **shas,
    }


# --- gates ------------------------------------------------------------------


def replayed_claims(events: list[LedgerEvent]) -> set[str]:
    """Claim keys whose current VERIFIED verdict was produced by a replay, not self-reported."""
    replayed: set[str] = set()
    for event in sorted(events, key=lambda e: e.seq):
        if event.event_type is EventType.WORKER_COMPLETE:
            for claim in event.payload["result"].get("claims", []):
                replayed.discard(claim_key(event.role, claim["claim_id"]))
        elif event.event_type is EventType.CLAIM_VERIFIED:
            key = claim_key(event.role, event.payload["claim_id"])
            if event.payload["verdict"] == ClaimVerdict.VERIFIED.value and event.payload.get("evidence"):
                replayed.add(key)
            else:
                replayed.discard(key)
    return replayed


def evaluate_g4_evidence(state: MissionState, *, replayed: set[str] | None = None) -> dict[str, Any]:
    """Every VERIFIED claim needs well-formed evidence.

    With ``replayed`` (see ``replayed_claims``) the evidence must also have come from a
    replay: a worker's own report of it is not enough.
    """
    unverified = []
    for key, claim in state.claims.items():
        if claim.verdict is not ClaimVerdict.VERIFIED:
            continue
        evidence = claim.evidence
        if evidence is None:
            ok = False
        elif evidence.mode is EvidenceMode.REPLAY_VERIFIED:
            ok = evidence.exit_code == 0 and bool(evidence.command.strip())
        else:
            ok = bool(SHA256_RE.fullmatch(evidence.artifact_hash or ""))
        if not ok or (replayed is not None and key not in replayed):
            unverified.append(key)
    return {"passed": not unverified, "unverified_claims": sorted(unverified)}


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
