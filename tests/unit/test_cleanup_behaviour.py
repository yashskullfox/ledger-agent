"""
Q-07: behaviour of the raw-data cleanup cycle (``core/cleanup.py``).  Every
directory it may purge, including the system temp dir, is redirected to ``tmp_path``.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

import pytest

import ledger_agent.core.audit as audit_mod
import ledger_agent.core.cleanup as cleanup
from ledger_agent.core import privacy

PREFIX = "ledger-agent-raw-"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="symlinks / uid")


@pytest.fixture
def events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(audit_mod, "audit", lambda event, **f: seen.append((event, f)))  # same signature
    return seen


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    raw, exp, tmp, outside = (tmp_path / n for n in ("raw_cache", "_tmp", "tmp", "outside"))
    for d in (raw, exp, tmp, outside):
        d.mkdir()
    (outside / "precious.txt").write_text("keep")
    monkeypatch.setattr(cleanup, "_RAW_CACHE_DIR", raw)
    monkeypatch.setattr(cleanup, "_EXPORT_TMP_DIR", exp)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    monkeypatch.setattr(cleanup, "_hooks", [])
    return raw, exp, tmp, outside


def _fill(d: Path):
    (d / "a.txt").write_text("x")
    (d / "sub").mkdir()
    (d / "sub" / "b.txt").write_text("y")


def test_cycle_purges_transients_but_keeps_the_directories_and_neighbours(dirs, events):
    raw, exp, tmp, outside = dirs
    _fill(raw)
    _fill(exp)
    (tmp / f"{PREFIX}1").mkdir()
    (tmp / f"{PREFIX}2").write_text("x")
    (tmp / "unrelated").write_text("x")
    cleanup.cycle_cleanup("job")
    assert raw.is_dir() and exp.is_dir()
    assert not list(raw.iterdir()) and not list(exp.iterdir())
    assert [p.name for p in tmp.iterdir()] == ["unrelated"]
    assert (outside / "precious.txt").exists()
    name, fields = events[-1]
    assert name == "cleanup.cycle"
    assert fields == {"raw_cache_removed": 2, "export_tmp_removed": 2,
                      "process_scratch_removed": 2, "hooks_ran": 0, "label": "job"}


@posix_only
def test_symlinks_are_removed_without_following_them(dirs, events):
    raw, exp, tmp, outside = dirs
    (raw / "link").symlink_to(outside, target_is_directory=True)
    (tmp / f"{PREFIX}dirlink").symlink_to(outside, target_is_directory=True)
    (tmp / f"{PREFIX}dangling").symlink_to(outside / "nope")
    cleanup.boot_cleanup()
    assert not list(raw.iterdir()) and not list(tmp.iterdir())
    assert (outside / "precious.txt").exists()
    assert events[-1][1]["process_scratch_removed"] == 2


@posix_only
def test_scratch_owned_by_another_user_is_left_and_audited(dirs, events, monkeypatch):
    tmp = dirs[2]
    (tmp / f"{PREFIX}foreign").write_text("x")
    monkeypatch.setattr(os, "geteuid", lambda: -1)
    cleanup.boot_cleanup()
    assert (tmp / f"{PREFIX}foreign").exists()
    assert "cleanup.skipped_foreign_uid" in [e for e, _ in events]


def test_boot_wipes_session_map_and_skips_hooks(dirs, events):
    ran = []
    cleanup.register_cleanup_hook(lambda: ran.append(1))
    privacy._stable_token("ACCOUNT", "synthetic")
    cleanup.boot_cleanup()
    assert not ran and not privacy._session_map
    assert events[-1][0] == "cleanup.boot" and "hooks_ran" not in events[-1][1]


def test_hooks_register_once_and_failures_do_not_stop_the_rest(dirs, events):
    ran = []

    def good():
        ran.append(1)

    def bad():
        raise RuntimeError("synthetic failure")

    for fn in (bad, good, good):
        cleanup.register_cleanup_hook(fn)
    cleanup.cycle_cleanup()
    assert ran == [1]
    assert events[-1][1]["hooks_ran"] == 1
    failed = [f for e, f in events if e == "cleanup.hook_failed"]
    assert failed[0]["error_type"] == "RuntimeError"


def test_run_cycle_cleans_up_and_reraises(dirs, events):
    raw = dirs[0]

    def job():
        with cleanup.run_cycle("job"):
            (cleanup.raw_cache_dir() / "f").write_text("x", encoding="utf-8")
            raise KeyError("boom")

    pytest.raises(KeyError, job)
    assert not list(raw.iterdir())
    assert [e for e, _ in events] == [
        "cycle.start", "cycle.error", "cleanup.cycle", "cycle.end"]


def test_busy_writer_skips_the_purge(dirs, events, monkeypatch):
    raw = dirs[0]
    (raw / "in_flight").write_text("x")

    class _Busy:
        def acquire(self, **kwargs):
            return False

    monkeypatch.setattr(cleanup, "_write_lock", _Busy())
    cleanup.cycle_cleanup("job")
    assert (raw / "in_flight").exists()
    assert events == [(
        "cleanup.skipped_busy", {"cleanup_event": "cleanup.cycle", "label": "job"})]


def test_write_lock_is_released_after_an_error():
    def job():
        with cleanup.hold_write_lock():
            raise ValueError("x")

    pytest.raises(ValueError, job)
    assert not cleanup._write_lock.locked()


def test_unremovable_entry_is_tolerated_and_missing_dir_is_zero(dirs, events, monkeypatch):
    raw, exp = dirs[0], dirs[1]
    (raw / "stuck").write_text("x")
    exp.rmdir()

    def boom(self, *a, **k):
        raise OSError("busy")

    monkeypatch.setattr(Path, "unlink", boom)
    cleanup.boot_cleanup()
    assert events[-1][1]["raw_cache_removed"] == 0
    assert events[-1][1]["export_tmp_removed"] == 0


def test_purge_can_drop_the_directory_itself(tmp_path):
    d = tmp_path / "gone"
    d.mkdir()
    (d / "f").write_text("x")
    assert cleanup._purge_directory(d, keep_dir=False) == 1 and not d.exists()


def test_export_tmp_dir_is_created(dirs):
    dirs[1].rmdir()
    assert cleanup.export_tmp_dir().is_dir()


@pytest.mark.parametrize("value", ["", None])
def test_empty_or_unset_override_never_targets_the_working_directory(value, monkeypatch):
    for name in ("FI_RAW_CACHE_DIR", "FI_EXPORT_TMP_DIR"):
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("_cleanup_copy", cleanup.__file__)
    copy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(copy)  # import only: nothing is purged
    assert copy._RAW_CACHE_DIR.name == "raw_cache"
    assert copy._EXPORT_TMP_DIR.name == "_tmp"
