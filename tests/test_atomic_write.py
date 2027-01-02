"""Unit tests for common.atomic_write -- used by the in-process rebuild that a
review decision triggers, while other requests may be reading the same files.
The property that matters is that a reader sees the whole old file or the
whole new one, never a truncated or half-written one."""
import os
import stat

import pytest

from common.atomic_write import atomic_write_text


def leftovers(directory):
    return [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]


@pytest.mark.parametrize("umask, mode", [(0o022, 0o644), (0o077, 0o600)])
def test_new_file_permissions_follow_the_umask(tmp_path, umask, mode):
    target = tmp_path / "out.json"
    previous = os.umask(umask)
    try:
        atomic_write_text(target, '{"a": 1}')
    finally:
        os.umask(previous)
    assert target.read_text() == '{"a": 1}'
    assert stat.S_IMODE(target.stat().st_mode) == mode
    assert leftovers(tmp_path) == []


def test_replaces_an_existing_file_and_keeps_its_mode(tmp_path):
    target = tmp_path / "out.json"
    target.write_text("old")
    os.chmod(target, 0o640)
    atomic_write_text(target, "new")
    assert target.read_text() == "new"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert leftovers(tmp_path) == []


def test_temp_file_is_never_more_readable_than_a_restricted_target(tmp_path, monkeypatch):
    """Check the mode at creation, before any chmod: someone who opens the temp
    file then keeps that descriptor even after the mode is tightened."""
    target = tmp_path / "out.json"
    target.write_text("old")
    os.chmod(target, 0o600)
    created_modes = []
    real_open = os.open

    def recording_open(path, flags, mode=0o777, **kwargs):
        fd = real_open(path, flags, mode, **kwargs)
        if str(path).endswith(".tmp"):
            created_modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return fd

    monkeypatch.setattr(os, "open", recording_open)
    previous = os.umask(0o022)
    try:
        atomic_write_text(target, "new")
    finally:
        os.umask(previous)
    assert created_modes == [0o600]


def test_reader_holding_the_old_file_still_sees_all_of_it(tmp_path):
    """The swap is a rename, not truncate-and-write: a read already in progress
    keeps the complete old contents instead of hitting an empty file."""
    target = tmp_path / "out.json"
    target.write_text("x" * 10_000)
    with target.open() as reader:
        reader.read(10)
        atomic_write_text(target, "new")
        assert len(reader.read()) == 10_000 - 10
    assert target.read_text() == "new"


def test_failed_write_leaves_the_original_and_no_temp_file(tmp_path):
    target = tmp_path / "out.json"
    target.write_text("original")
    with pytest.raises(TypeError):
        atomic_write_text(target, 123)  # not a str: fails mid-write
    assert target.read_text() == "original"
    assert leftovers(tmp_path) == []
