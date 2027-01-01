"""
Q-07: behaviour of the audit trail (``core/audit.py``).  Synthetic values only;
every log is written under ``tmp_path``.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import ledger_agent.core.audit as audit_mod

ACCOUNT = "".join(str(i % 10) for i in range(1, 13))  # synthetic 12-digit run
PARTNER = "Thaddeus Wrenfield"  # synthetic


def _arm(mod, monkeypatch, directory):
    for name, value in (("_DISABLED", False), ("_AUDIT_DIR", directory),
                        ("_initialised", False), ("_run_id", None),
                        ("_log_path", None), ("_ended_run_id", None)):
        monkeypatch.setattr(mod, name, value)


@pytest.fixture
def audit_dir(tmp_path, monkeypatch):
    registered = []
    monkeypatch.setattr("atexit.register", registered.append)
    monkeypatch.setenv("FI_PARTNER_1_NAME", PARTNER)
    directory = tmp_path / "audit"
    _arm(audit_mod, monkeypatch, directory)
    return directory


def _events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _age(path, days):
    then = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    os.utime(path, (then, then))


def test_events_are_jsonl_stamped_with_the_run_id(audit_dir):
    audit_mod.audit("import.start", report_id="balance_sheet")
    run_id = audit_mod.current_run_id()
    path = audit_mod.current_log_path()
    assert path == audit_dir / f"run-{run_id}.jsonl"
    events = _events(path)
    assert [e["event"] for e in events] == ["audit.session.start", "import.start"]
    assert {e["run_id"] for e in events} == {run_id}
    assert all(e["ts"] for e in events)
    assert events[1]["report_id"] == "balance_sheet"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_log_file_is_owner_only(audit_dir):
    assert stat.S_IMODE(audit_mod.current_log_path().stat().st_mode) == 0o600


def test_no_raw_account_numbers_or_names_reach_the_file(audit_dir):
    audit_mod.audit(
        "x", note=f"account {ACCOUNT}", as_int=int(ACCOUNT), amount=Decimal(ACCOUNT),
        nested={"rows": [(f"paid to {PARTNER}",)]}, flag=True, missing=None,
    )
    raw = audit_mod.current_log_path().read_text(encoding="utf-8")
    assert ACCOUNT not in raw
    assert "Thaddeus" not in raw and "Wrenfield" not in raw
    event = _events(audit_mod.current_log_path())[-1]
    assert event["flag"] is True and event["missing"] is None


def test_api_key_value_is_replaced_not_persisted(audit_dir):
    key = "sk-" + "a1B2" * 12
    audit_mod.audit("x", header=key)
    assert key not in audit_mod.current_log_path().read_text(encoding="utf-8")
    assert _events(audit_mod.current_log_path())[-1]["header"].startswith("[REDACTED:")


def test_markers_replace_values_when_privacy_module_is_unavailable(audit_dir, monkeypatch):
    monkeypatch.setitem(sys.modules, "ledger_agent.core.privacy", None)
    audit_mod.audit("x", note=ACCOUNT, flag=False)
    event = _events(audit_mod.current_log_path())[-1]
    assert event["note"] == "[AUDIT_REDACT_UNAVAILABLE]" and event["flag"] is False


def test_unencodable_value_does_not_raise(audit_dir):
    audit_mod.audit("x", name="bad\udcff")  # surrogate-escaped filename byte
    assert _events(audit_mod.current_log_path())[-1]["event"] == "x"


def test_write_failure_is_swallowed(audit_dir, monkeypatch, tmp_path):
    audit_mod.audit("first")
    monkeypatch.setattr(audit_mod, "_log_path", tmp_path)  # a directory: OSError
    audit_mod.audit("second")


def test_uncreatable_dir_makes_audit_a_silent_no_op(audit_dir, monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(audit_mod, "_AUDIT_DIR", blocker / "sub")
    audit_mod.audit("x", note="y")
    assert audit_mod.current_log_path() is None and audit_mod.current_run_id() is None


def test_touch_failure_still_logs(audit_dir, monkeypatch):
    def boom(*a, **k):
        raise OSError("no")

    monkeypatch.setattr("pathlib.Path.touch", boom)
    audit_mod.audit("x")
    assert _events(audit_mod.current_log_path())[-1]["event"] == "x"


def test_disabled_writes_nothing(audit_dir, monkeypatch):
    monkeypatch.setattr(audit_mod, "_DISABLED", True)
    audit_mod.audit("x")
    audit_mod.shutdown_audit()
    assert audit_mod.current_run_id() is None and audit_mod.current_log_path() is None
    assert audit_mod.refresh_audit_log() == ""
    assert not audit_dir.exists()


def test_purge_removes_only_expired_run_logs(audit_dir):
    audit_dir.mkdir()
    old, fresh, other = (audit_dir / n for n in ("run-old.jsonl", "run-new.jsonl", "keep.txt"))
    for f in (old, fresh, other):
        f.write_text("{}\n")
    _age(old, 30)
    _age(other, 30)
    audit_mod.audit("x")
    assert not old.exists() and fresh.exists() and other.exists()


def test_purge_tolerates_unlink_failure_and_missing_dir(audit_dir, monkeypatch):
    audit_mod._purge_old_runs()  # directory does not exist yet
    audit_dir.mkdir()
    old = audit_dir / "run-old.jsonl"
    old.write_text("{}\n")
    _age(old, 30)

    def boom(self, *a, **k):
        raise OSError("busy")

    monkeypatch.setattr("pathlib.Path.unlink", boom)
    audit_mod.audit("x")
    assert old.exists()


def test_rotation_keeps_the_old_file_and_links_the_runs(audit_dir):
    audit_mod.audit("before")
    first_id, first_path = audit_mod.current_run_id(), audit_mod.current_log_path()
    second_id = audit_mod.refresh_audit_log()
    assert second_id != first_id and first_path.exists()
    last = _events(audit_mod.current_log_path())[-1]
    assert last["event"] == "audit.session.rotated" and "previous_run_id" in last


def test_shutdown_writes_one_end_marker(audit_dir):
    audit_mod.audit("x")
    audit_mod.shutdown_audit()
    audit_mod.shutdown_audit()
    names = [e["event"] for e in _events(audit_mod.current_log_path())]
    assert names.count("audit.session.end") == 1


def test_env_sets_audit_dir_and_retention(tmp_path, monkeypatch):
    monkeypatch.setenv("FI_AUDIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("FI_AUDIT_RETENTION_DAYS", "3")
    monkeypatch.setenv("FI_AUDIT_DISABLED", "0")
    monkeypatch.setattr("atexit.register", lambda fn: None)
    # A fresh copy, so the shared module's import-time settings are untouched.
    spec = importlib.util.spec_from_file_location("_audit_copy", audit_mod.__file__)
    copy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(copy)
    copy.audit("x")
    assert copy.current_log_path().parent == tmp_path / "elsewhere"
    assert _events(copy.current_log_path())[0]["retention_days"] == 3
