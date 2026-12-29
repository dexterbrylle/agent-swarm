"""Locate the bundled defaults in a checkout, an sdist, or an installed wheel."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from importlib import metadata, resources
from pathlib import Path
from tempfile import NamedTemporaryFile

try:  # importlib.resources is not a package before 3.11
    from importlib.resources.abc import Traversable
except ImportError:  # pragma: no cover - Python 3.10
    from importlib.abc import Traversable

_PACKAGE = "asw"
_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or "~/.cache").expanduser() / "agent-swarm" / "data"


def _bundled(*parts: str) -> Traversable:
    return resources.files(_PACKAGE).joinpath("data", *parts)


def _materialize(traversable: Traversable, name: str) -> Path | None:
    """Return a real path, copying zip-packaged defaults into the user cache."""
    if not traversable.exists():
        return None
    real = Path(str(traversable))
    if traversable.is_file() and real.is_file():
        return real
    if traversable.is_dir() and real.is_dir():
        return real
    destination = _CACHE / name
    if traversable.is_file():
        _write(destination, traversable.read_bytes())
    else:
        _copy_tree(traversable, destination)
    return destination


def _write(destination: Path, payload: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("wb", dir=destination.parent, delete=False) as handle:
        handle.write(payload)
    os.chmod(handle.name, 0o644)
    os.replace(handle.name, destination)


def _copy_tree(source: Traversable, destination: Path) -> None:
    for entry in source.iterdir():
        target = destination / entry.name
        if entry.is_dir():
            _copy_tree(entry, target)
        else:
            _write(target, entry.read_bytes())


def _checkout_path(*parts: str, from_cwd: bool = True) -> Path | None:
    """Find a source-checkout file without assuming a fixed package depth."""
    starts = [Path.cwd()] if from_cwd else []
    try:
        starts.append(Path(__file__).resolve().parent)
    except (NameError, OSError):
        pass
    seen: set[Path] = set()
    for start in starts:
        for parent in (start, *start.parents):
            if parent in seen or not (parent / "pyproject.toml").is_file():
                continue
            seen.add(parent)
            candidate = parent.joinpath(*parts)
            if candidate.exists():
                return candidate
    return None


def package_version() -> str:
    try:
        return metadata.version("agent-swarm") or "unknown"
    except metadata.PackageNotFoundError:
        pass
    try:
        checkout = _checkout_path("pyproject.toml", from_cwd=False)
        if checkout is not None:
            with checkout.open("rb") as file:
                project = tomllib.load(file).get("project")
            if isinstance(project, dict) and project.get("name") == "agent-swarm":
                version = project.get("version")
                if isinstance(version, str) and version:
                    return version
    except (OSError, ValueError):
        pass
    return "unknown"


def _cellar_keg(path: Path) -> Path | None:
    return next((part for part in (path, *path.parents)
                 if part.parent.name == "agent-swarm" and part.parent.parent.name == "Cellar"), None)


def stable_path(path: str | os.PathLike[str]) -> str:
    """Use the Homebrew opt path when it names the same file in the active keg."""
    original = os.fspath(path)
    source = Path(path)
    keg = _cellar_keg(source)
    if keg is not None:
        opt = keg.parents[2] / "opt" / "agent-swarm"
        candidate = opt / source.relative_to(keg)
        try:
            if opt.samefile(keg) and candidate.samefile(source):
                return str(candidate)
        except OSError:
            pass
    return original


def _same_dir(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def safe_python_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy ``env`` without empty or relative ``PYTHONPATH`` entries.

    If a dropped entry points at this running package, prepend its absolute parent
    directory so self-launched ``python -P -m asw.cli`` still imports this checkout.
    """
    out = dict(os.environ if env is None else env)
    raw = out.get("PYTHONPATH")
    if raw is None:
        return out
    if not raw:
        out.pop("PYTHONPATH", None)
        return out
    pkg_root = str(Path(__file__).resolve().parents[1])
    kept: list[str] = []
    dropped_self = False
    for entry in raw.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            if _same_dir(entry or ".", pkg_root):
                dropped_self = True
            continue
        kept.append(entry)
    if dropped_self and not any(_same_dir(p, pkg_root) for p in kept):
        kept.insert(0, stable_path(pkg_root))
    if kept:
        out["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        out.pop("PYTHONPATH", None)
    return out


def default_config_text() -> str:
    """Return the bundled agentswarm.toml text."""
    bundled = _bundled("agentswarm.toml")
    if bundled.is_file():
        return bundled.read_text(encoding="utf-8")
    checkout = _checkout_path("agentswarm.toml")
    if checkout is not None:
        return checkout.read_text(encoding="utf-8")
    raise FileNotFoundError("Bundled agentswarm.toml is missing; reinstall agent-swarm")


def default_config_path() -> Path | None:
    """Return a real path to agentswarm.toml, or None when nothing is bundled."""
    path = _materialize(_bundled("agentswarm.toml"), "agentswarm.toml")
    return path if path is not None else _checkout_path("agentswarm.toml")


def default_doctrine_text(name: str = "worker.md") -> str:
    """Return one bundled doctrine file, raising FileNotFoundError when absent."""
    if Path(name).name != name or name in ("", ".", ".."):
        raise ValueError(f"Invalid doctrine file name: {name!r}")
    bundled = _bundled("doctrine", name)
    if bundled.is_file():
        return bundled.read_text(encoding="utf-8")
    checkout = _checkout_path("doctrine", name)
    if checkout is not None:
        return checkout.read_text(encoding="utf-8")
    raise FileNotFoundError(f"No bundled doctrine file: {name}")


def default_skill_dir() -> Path:
    """Return a real directory holding SKILL.md and its playbooks."""
    keg = _cellar_keg(Path(__file__).resolve())
    if keg is not None:
        opt = Path(stable_path(keg))
        shared = opt / "share" / "agent-swarm" / "skills" / "agent-swarm-skill"
        if opt != keg and (shared / "SKILL.md").is_file():
            return shared
    path = _materialize(_bundled("skills", "agent-swarm-skill"), "skills/agent-swarm-skill")
    if path is not None and (path / "SKILL.md").is_file():
        return Path(stable_path(path))
    checkout = _checkout_path("skills", "agent-swarm-skill")
    if checkout is not None and (checkout / "SKILL.md").is_file():
        return checkout
    raise FileNotFoundError("Bundled agent-swarm-skill directory is missing")
