"""Unit tests for shared.asset_freshness.get_asset_last_updated."""
import os
import time

from shared.asset_freshness import get_asset_last_updated


def test_missing_path_returns_none(tmp_path):
    assert get_asset_last_updated(str(tmp_path / "does-not-exist")) is None


def test_file_mtime_is_reported(tmp_path):
    f = tmp_path / "cache.bin"
    f.write_bytes(b"data")
    result = get_asset_last_updated(str(f))
    assert result is not None
    assert result["age_seconds"] < 60
    assert result["age_human"].endswith("s ago")


def test_directory_uses_newest_file(tmp_path):
    d = tmp_path / "db"
    d.mkdir()
    old = d / "old.bin"
    old.write_bytes(b"old")
    os.utime(old, (time.time() - 90 * 86400, time.time() - 90 * 86400))
    new = d / "new.bin"
    new.write_bytes(b"new")
    result = get_asset_last_updated(str(d))
    assert result is not None
    # newest file wins → seconds, not the 90-day-old file
    assert result["age_seconds"] < 3600
    assert result["age_human"].endswith("s ago")


def test_directory_mtime_wins_over_old_files(tmp_path):
    # grype creates its schema subdir (e.g. 6/) with 0700; readers that cannot
    # traverse it silently skip its contents. The cache dir's own mtime changed
    # when the subdir appeared, so the age must not stay pinned to old files.
    d = tmp_path / "data"
    d.mkdir()
    old = d / "old.bin"
    old.write_bytes(b"old")
    os.utime(old, (time.time() - 90 * 86400, time.time() - 90 * 86400))
    os.utime(d, (time.time(), time.time()))
    result = get_asset_last_updated(str(d))
    assert result is not None
    assert result["age_seconds"] < 3600
    assert result["age_human"].endswith("s ago")


def test_empty_directory_falls_back_to_dir_mtime(tmp_path):
    d = tmp_path / "empty"
    d.mkdir()
    result = get_asset_last_updated(str(d))
    assert result is not None
    assert result["age_seconds"] < 3600