import os
import stat

import pytest

from plan.common import files


def test_exclusive_lock_rejects_overlap_and_releases_after_failure(tmp_path):
    path = tmp_path / ".lock"
    with pytest.raises(RuntimeError, match="interrupted"), files.exclusive_lock(path):
        inode = path.stat().st_ino
        with pytest.raises(files.LockUnavailableError), files.exclusive_lock(path):
            pytest.fail("a second writer acquired the lease")
        raise RuntimeError("interrupted")

    with files.exclusive_lock(path):
        assert path.stat().st_ino == inode


def test_body_contention_is_not_reported_as_lock_contention(tmp_path):
    with (
        pytest.raises(BlockingIOError, match="body error") as caught,
        files.exclusive_lock(tmp_path / ".lock"),
    ):
        raise BlockingIOError("body error")
    assert not isinstance(caught.value, files.LockUnavailableError)


def test_atomic_writer_publishes_only_after_context_exit(tmp_path):
    path = tmp_path / "data"
    path.write_bytes(b"previous")
    with files.atomic_writer(path) as stream:
        stream.write(b"complete")
        assert path.read_bytes() == b"previous"

    assert path.read_bytes() == b"complete"
    assert list(tmp_path.iterdir()) == [path]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_directory_sync_failure_reports_already_published_file(monkeypatch, tmp_path):
    path = tmp_path / "data"
    path.write_bytes(b"previous")
    sync = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        sync(fd)

    monkeypatch.setattr(files.os, "fsync", fail_directory)
    with (
        pytest.raises(OSError, match="directory sync failed"),
        files.atomic_writer(path) as stream,
    ):
        stream.write(b"complete")
    assert path.read_bytes() == b"complete"
    assert list(tmp_path.iterdir()) == [path]


def test_directory_creation_preserves_existing_files_and_permissions(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o700)
    new = existing / "nested" / "directory"
    files.ensure_directory(new)
    assert stat.S_IMODE(existing.stat().st_mode) == 0o700
    assert stat.S_IMODE(new.stat().st_mode) & 0o007 == 0
    marker = existing / "marker"
    marker.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        files.ensure_directory(marker / "child")
    assert marker.read_bytes() == b"keep"
