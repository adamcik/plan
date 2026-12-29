"""POSIX file coordination and crash-durable publication.

Atomic replacement prevents partial reads; it does not serialize writers. Callers
that update shared state must hold a lock for the whole read/modify/write cycle.
Synchronization errors propagate rather than silently weakening durability.
"""

import fcntl
import os
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO


class LockUnavailableError(BlockingIOError):
    """Another cooperating writer already holds the requested lock."""


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Acquire an advisory lock without waiting; the parent must already exist.

    Leave the lock file in place on release. Unlinking it would allow another
    process to lock a different inode while a previous participant still uses it.
    Only acquisition contention becomes LockUnavailableError; body errors pass
    through unchanged.
    """
    with path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LockUnavailableError(f"another writer holds {path}") from error

        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@contextmanager
def atomic_writer(path: Path) -> Iterator[BinaryIO]:
    """Publish complete binary content; the parent directory must already exist.

    Until replacement, failures leave the destination unchanged. On success,
    synchronize the file before replacement and the parent afterward. A final
    directory-sync failure is reported even though replacement is already visible.
    Temporary files stay on the destination filesystem and are removed on exit.
    """
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            yield stream
            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def ensure_directory(path: Path) -> None:
    """Create missing ancestors privately and persist their directory entries.

    Existing directories and their permissions are left unchanged. A file at any
    required directory path is an error, not something to replace.
    """
    if path.is_dir():
        return

    ensure_directory(path.parent)
    try:
        path.mkdir(mode=0o750)
    except FileExistsError:
        if not path.is_dir():
            raise

    _sync_directory(path)
    _sync_directory(path.parent)


def _sync_directory(path: Path) -> None:
    with ExitStack() as cleanup:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        cleanup.callback(os.close, fd)
        os.fsync(fd)
