"""Directories that one asw command creates and may have to take back.

The rules: nothing is visible under its final name until it is complete, a name is never taken from
someone else, and a rollback removes only the very directory this command made. What a path
held earlier proves nothing, so ownership is an inode or a held lock, never an ``exists()`` check.
"""

from __future__ import annotations

import errno
import fcntl
import glob
import os
import shutil
import stat
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from asw.fsutil import open_lock, private_mkdir

_STAGING_MARKER = ".asw-staging"


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def _chmod_directory(path: Path, mode: int) -> None:
    """Set a directory's mode without following links, even where chmod follow_symlinks is unsupported."""
    flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM):
            raise
        # A directory created as 000 by a restrictive umask cannot be opened; chmod it by path after checking.
        before = os.lstat(path)
        if not stat.S_ISDIR(before.st_mode):
            raise
        os.chmod(path, mode)
        after = os.lstat(path)
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            raise OSError(errno.ENOENT, f"Directory changed while setting mode: {path}")
    else:
        try:
            os.fchmod(fd, mode)
        finally:
            os.close(fd)


def _delete_tree(path: Path, identity: tuple[int, int]) -> None:
    """Delete the directory with this ``identity``, if it is still the one at ``path``."""
    if _identity(path) != identity:
        return
    try:
        os.rmdir(path)  # an empty directory needs no descriptor
    except OSError:
        pass
    else:
        return
    try:
        for count, (_, _, _, fd) in enumerate(os.fwalk(path)):  # through descriptors; does not follow links
            info = os.fstat(fd)
            if count == 0 and (info.st_dev, info.st_ino) != identity:
                return
            os.fchmod(fd, 0o700)  # bundles are read-only
    except OSError:
        pass  # rmtree removes what it can
    if _identity(path) == identity:
        shutil.rmtree(path, ignore_errors=True)


@dataclass(frozen=True)
class OwnedDirectory:
    """A directory this process put at ``path``."""

    path: Path
    identity: tuple[int, int]
    previous_mode: int | None = None
    created: bool = False

    def is_ours(self) -> bool:
        return _identity(self.path) == self.identity

    def discard(self) -> bool:
        """Remove it, unless something else is at its path by now. True if it was removed."""
        # Hold the directory open from the check to the rename. An open inode cannot be freed, so a
        # directory swapped in meanwhile gets a new inode number even on file systems that reuse
        # numbers at once (ext4 does), and the identity check after the rename sees the swap.
        try:
            pin: int | None = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno not in (errno.EMFILE, errno.ENFILE):
                return False
            pin = None  # out of descriptors: check by path, without the pin
        try:
            if pin is None:
                found = _identity(self.path)
            else:
                info = os.fstat(pin)
                found = (info.st_dev, info.st_ino)
            if found != self.identity:
                return False
            aside = self.path.with_name(f".{self.path.name}.staging-{uuid.uuid4().hex}")
            try:
                os.rename(self.path, aside)
            except OSError:
                return False
            if _identity(aside) != self.identity:  # swapped since the check: give it back
                if not os.path.lexists(self.path):
                    os.rename(aside, self.path)
                return False
        finally:
            if pin is not None:
                os.close(pin)
        _restore_empty(self.path, self.previous_mode)
        _delete_tree(aside, self.identity)
        return True


def _restore_empty(path: Path, mode: int | None) -> None:
    if mode is not None:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            return
        _chmod_directory(path, mode)


def _staging_proof(path: Path, identity: tuple[int, int]) -> bytes:
    return f"asw staging {identity[0]}:{identity[1]} {path.name}\n".encode("utf-8", "surrogateescape")


def _is_owned_staging(path: Path, fd: int, identity: tuple[int, int]) -> bool:
    try:
        marker = os.open(_STAGING_MARKER, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
        try:
            info = os.fstat(marker)
            proof = _staging_proof(path, identity)
            return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and os.read(marker, len(proof) + 1) == proof)
        finally:
            os.close(marker)
    except OSError:
        return False


def _remove_abandoned(target: Path) -> None:
    """Delete staging directories whose command died. A live one holds a lock on its directory."""
    for path in target.parent.glob(f".{glob.escape(target.name)}.staging-*"):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            continue
        else:
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            if _is_owned_staging(path, fd, identity):
                OwnedDirectory(path, identity).discard()
        finally:
            os.close(fd)


@contextmanager
def staged_directory(target: Path) -> Iterator[Path]:
    """A private directory beside ``target`` to fill. Pass it to ``publish``; otherwise it is deleted."""
    private_mkdir(target.parent)
    _remove_abandoned(target)
    for _ in range(20):
        staging = target.with_name(f".{target.name}.staging-{uuid.uuid4().hex}")
        os.mkdir(staging, 0o700)
        identity = _identity(staging)
        fd = None
        try:
            _chmod_directory(staging, 0o700)  # whatever the umask
            fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(fd)
            if identity == (info.st_dev, info.st_ino) and _identity(staging) == identity:
                break
            lost: OSError | None = None
        except (FileNotFoundError, BlockingIOError) as exc:
            lost = exc
        except BaseException:
            if fd is not None:
                os.close(fd)
            if identity is not None:
                OwnedDirectory(staging, identity).discard()
            raise
        if fd is not None:
            os.close(fd)
        if identity is not None:
            OwnedDirectory(staging, identity).discard()
    else:
        raise RuntimeError(f"Could not keep a staging directory beside {target}") from lost
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        marker = os.open(_STAGING_MARKER, flags, 0o600, dir_fd=fd)
        with os.fdopen(marker, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(_staging_proof(staging, identity))
        yield staging
    finally:
        try:
            OwnedDirectory(staging, identity).discard()
        finally:
            os.close(fd)


def publish(staging: Path, target: Path) -> OwnedDirectory:
    """Give a finished staging directory its final name in one step. Never replaces anything but an empty
    directory: the system refuses to rename over one with content."""
    identity = _identity(staging)
    assert identity is not None
    mode = stat.S_IMODE(staging.stat().st_mode)
    _chmod_directory(staging, mode | stat.S_IWUSR)
    try:
        (staging / _STAGING_MARKER).unlink(missing_ok=True)
    finally:
        _chmod_directory(staging, mode)
    previous_mode = None
    try:
        with suppress(FileNotFoundError):
            info = target.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"{target} already exists and is not a directory")
            os.rmdir(target)  # macOS does not rename over an empty directory
            previous_mode = stat.S_IMODE(info.st_mode)
        os.rename(staging, target)
    except OSError as exc:
        occupied = os.path.lexists(target)
        _restore_empty(target, previous_mode)
        if occupied:
            raise ValueError(f"{target} already exists and is not empty; remove it "
                             f"(chmod -R u+w first: bundles are read-only), or choose another path") from exc
        raise
    except BaseException:
        _restore_empty(target, previous_mode)
        raise
    return OwnedDirectory(target, identity, previous_mode)


@contextmanager
def claimed_directory(path: Path) -> Iterator[OwnedDirectory]:
    """Create ``path`` (or take an empty one nobody claims) for a tool that fills it in place, like git."""
    private_mkdir(path.parent)
    busy = ValueError(f"{path} already exists; remove it if no mission uses it")
    made = False
    try:
        os.mkdir(path, 0o700)
        made = True
    except FileExistsError:
        pass
    if made:
        _chmod_directory(path, 0o700)  # whatever the umask; never through a link
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise busy from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise busy from exc
        info = os.fstat(fd)
        if _identity(path) != (info.st_dev, info.st_ino) or os.listdir(fd):
            raise busy
        yield OwnedDirectory(path, (info.st_dev, info.st_ino), created=made)
    finally:
        os.close(fd)


@contextmanager
def exclusive(lock: Path, busy: str, *, wait: bool = False) -> Iterator[None]:
    """Hold ``lock`` for the block; raise ``busy`` if another process has it, unless told to wait."""
    private_mkdir(lock.parent)
    fd = open_lock(lock)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise RuntimeError(busy) from exc
        yield
    finally:
        os.close(fd)
