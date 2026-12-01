"""P-17: entity-name protection fails closed when the DB name list can't be read.

Synthetic data only.  Behaviour: DB file exists but the entity read fails ->
``redact()`` (egress scopes) and ``audit_egress()`` raise PrivacyLeakError with
category ``protected_names_unavailable``; the ``log`` scope keeps working.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from ledger_agent.core import config as _cfg
from ledger_agent.core import privacy
from ledger_agent.core.privacy import PrivacyLeakError

ENTITY = "Zorvath Quillmont Holdings"
CAT = "protected_names_unavailable"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(_cfg, "AI_EGRESS_MODE", "redact")
    monkeypatch.setattr(_cfg, "PRIVACY_ENTITY_NAME", "")
    monkeypatch.delenv("FI_PRIVACY_ENTITY_NAME", raising=False)
    for key in list(os.environ):
        if key.startswith("FI_PARTNER_") and key.endswith("_NAME"):
            monkeypatch.delenv(key, raising=False)
    privacy._reset_session()
    privacy.refresh_protected_names()
    yield
    privacy._reset_session()
    privacy.refresh_protected_names()


def _point(monkeypatch, path):
    monkeypatch.setenv("FI_DB_PATH", str(path))
    privacy.refresh_protected_names()


def _good_db(path, with_entity=True):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE entities (name TEXT)")
    if with_entity:
        conn.execute("INSERT INTO entities VALUES (?)", (ENTITY,))
    conn.commit()
    conn.close()


def _corrupt_db(path):
    path.write_bytes(b"this is not a sqlite database " * 50)


def _fp(path):
    st = path.stat()
    return (st.st_mtime_ns, st.st_size, path.read_bytes())


def test_corrupt_db_blocks_audit_egress(tmp_path, monkeypatch):
    db = tmp_path / "c.db"
    _corrupt_db(db)
    _point(monkeypatch, db)
    with pytest.raises(PrivacyLeakError) as ei:
        privacy.audit_egress({"note": "harmless text"})
    msg = str(ei.value)
    assert CAT in msg and str(db) not in msg and "c.db" not in msg


@pytest.mark.parametrize("scope", ["openai", "ai_classification", "ai_context", "mcp_response"])
def test_corrupt_db_blocks_redact_in_egress_scopes(tmp_path, monkeypatch, scope):
    db = tmp_path / "c.db"
    _corrupt_db(db)
    _point(monkeypatch, db)
    with pytest.raises(PrivacyLeakError) as ei:
        privacy.redact("coffee shop", scope=scope)
    assert CAT in str(ei.value)


def test_locked_or_unreadable_db_simulated(tmp_path, monkeypatch):
    db = tmp_path / "l.db"
    _good_db(db)
    _point(monkeypatch, db)

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite3, "connect", boom)
    with pytest.raises(PrivacyLeakError) as ei:
        privacy.audit_egress("hello")
    assert CAT in str(ei.value)
    with pytest.raises(PrivacyLeakError):
        privacy.redact("hello", scope="openai")


def test_permission_error_blocks(tmp_path, monkeypatch):
    db = tmp_path / "p.db"
    _good_db(db)
    _point(monkeypatch, db)

    def boom(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(sqlite3, "connect", boom)
    with pytest.raises(PrivacyLeakError):
        privacy.audit_egress("hello")


def test_missing_entities_table_is_env_only(tmp_path, monkeypatch):
    db = tmp_path / "s.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE other (x TEXT)")
    conn.commit()
    conn.close()
    _point(monkeypatch, db)
    privacy.audit_egress("harmless")
    assert privacy.redact("harmless", scope="openai")[0] == "harmless"
    assert privacy.protected_names_unavailable() is False


def test_zero_entities_is_env_only(tmp_path, monkeypatch):
    db = tmp_path / "z.db"
    _good_db(db, with_entity=False)
    _point(monkeypatch, db)
    privacy.audit_egress("harmless")


def test_missing_db_is_env_only_and_not_created(tmp_path, monkeypatch):
    db = tmp_path / "nope" / "absent.db"
    _point(monkeypatch, db)
    privacy.audit_egress("harmless")
    privacy.redact("harmless", scope="openai")
    assert not db.exists() and not db.parent.exists()


def test_recovery_after_db_becomes_readable(tmp_path, monkeypatch):
    db = tmp_path / "r.db"
    _corrupt_db(db)
    _point(monkeypatch, db)
    with pytest.raises(PrivacyLeakError):
        privacy.audit_egress("x")
    with pytest.raises(PrivacyLeakError):  # still failing, retried, not poisoned
        privacy.audit_egress("x")
    db.unlink()
    _good_db(db)
    privacy.audit_egress("harmless")  # no refresh needed
    assert privacy.protected_names_unavailable() is False
    # and the recovered list is really in force
    with pytest.raises(PrivacyLeakError):
        privacy.audit_egress(f"paid {ENTITY}")
    assert ENTITY not in privacy.redact(f"paid {ENTITY}", scope="openai")[0]


def test_retry_after_transient_failure_without_file_change(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    _good_db(db)
    _point(monkeypatch, db)
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: (_ for _ in ()).throw(
        sqlite3.OperationalError("database is locked")))
    with pytest.raises(PrivacyLeakError):
        privacy.audit_egress("x")
    monkeypatch.setattr(sqlite3, "connect", real)
    privacy.audit_egress("harmless")


def test_log_scope_keeps_working(tmp_path, monkeypatch):
    db = tmp_path / "c.db"
    _corrupt_db(db)
    _point(monkeypatch, db)
    monkeypatch.setenv("FI_PARTNER_1_NAME", "Brandel Xyloquist")
    text, _ = privacy.redact("paid Brandel Xyloquist today", scope="log")
    assert "Brandel" not in text and "Xyloquist" not in text
    import logging
    rec = logging.LogRecord("x", logging.INFO, "f", 1, "paid Brandel Xyloquist", (), None)
    assert privacy.PrivacyFilter().filter(rec) is True
    assert "Brandel" not in rec.msg


def test_db_not_created_or_modified(tmp_path, monkeypatch):
    good = tmp_path / "g.db"
    _good_db(good)
    bad = tmp_path / "b.db"
    _corrupt_db(bad)
    before = (_fp(good), _fp(bad))
    for db in (good, bad):
        _point(monkeypatch, db)
        try:
            privacy.audit_egress("x")
        except PrivacyLeakError:
            pass
    assert (_fp(good), _fp(bad)) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b.db", "g.db"]


def test_message_has_category_only(tmp_path, monkeypatch):
    db = tmp_path / "secretname.db"
    _corrupt_db(db)
    _point(monkeypatch, db)
    for call in (lambda: privacy.audit_egress("x"),
                 lambda: privacy.redact("x", scope="openai")):
        with pytest.raises(PrivacyLeakError) as ei:
            call()
        assert CAT in str(ei.value)
        assert "secretname" not in str(ei.value) and str(tmp_path) not in str(ei.value)
