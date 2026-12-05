"""G-03: goal_check --import-preview (synthetic temp folders and DBs only)."""
from __future__ import annotations

import hashlib
import importlib.util
import logging
import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ledger_agent.core import api
from ledger_agent.core.database import (
    AccountRepo,
    EntityRepo,
    ImportRegistry,
    TransactionRepo,
)
from ledger_agent.core.intelligence import memory as memory_mod
from ledger_agent.core.models import Account, AccountType, Entity, Transaction, TransactionType

ROOT = Path(__file__).resolve().parents[2]


def _load():
    prev = logging.root.manager.disable
    spec = importlib.util.spec_from_file_location("goal_check_preview", ROOT / "scripts"
                                                  / "goal_check.py")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    finally:
        logging.disable(prev)
    return mod


gc = _load()


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    mem = memory_mod.ClassificationMemory(tmp_path / "mem.json")
    mem._rules = []
    monkeypatch.setattr(memory_mod, "_memory", mem)


def _acct(ent, atype, num="1111"):
    a = Account(entity_id=ent.id, name="x", institution="BANK_X", account_type=atype,
                account_number_masked=num)
    AccountRepo.upsert(a)
    return a


@pytest.fixture
def real_db(db):
    ent = Entity(name="ENTITY_A", entity_type="llc", state="XX")
    EntityRepo.upsert(ent)
    a = _acct(ent, AccountType.CHECKING)
    for month in (1, 3):
        period = f"2026-{month:02d}"
        TransactionRepo.bulk_insert([Transaction(
            account_id=a.id, date=date(2026, month, 5), description="x", amount=Decimal("-5"),
            transaction_type=TransactionType.DEBIT, statement_period=period)])
        ImportRegistry.record("f.pdf", "bank_x_checking", a.id, period)
    return db


def _fake_import(monkeypatch, rows, failed=()):
    """rows: (account_type, period, parser_id) written into whichever DB is configured."""
    def fake(folder, **_kw):
        import os

        conn = sqlite3.connect(os.environ["FI_DB_PATH"])
        ent = Entity(name="ENTITY_A", entity_type="llc", state="XX")
        EntityRepo.upsert(ent)
        ids: dict = {}
        for n, (atype, period, parser) in enumerate(rows):
            if atype not in ids:
                a = _acct(ent, AccountType.CHECKING, num=str(2000 + n))
                conn.execute("UPDATE accounts SET account_type=? WHERE id=?", (atype, a.id))
                conn.commit()
                ids[atype] = a.id
            ImportRegistry.record("f.pdf", parser, ids[atype], period)
        conn.close()
        return api.ImportReport(imported=len(rows), skipped=1, failed=len(failed),
                                failed_files=list(failed))

    monkeypatch.setattr(api, "import_statements", fake)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_set_difference_filled_and_failures(real_db, tmp_path, monkeypatch):
    folder = tmp_path / "stm"
    folder.mkdir()
    (folder / "a.pdf").write_bytes(b"x")
    (folder / "b.pdf").write_bytes(b"x")
    monkeypatch.setattr(gc, "_failure_reason",
                        lambda p: "no_parser" if p.name == "a.pdf" else "parse_error")
    _fake_import(monkeypatch, [
        ("checking", "2026-01", "bank_x_checking"),   # already in real DB
        ("checking", "2026-02", "bank_x_checking"),   # fills the gap
        ("brokerage", "2026-02", "broker_y"),         # new, fills nothing
    ], failed=["a.pdf", "b.pdf"])
    before = _sha(real_db)
    out = gc._import_preview_lines(str(folder))
    assert _sha(real_db) == before
    assert out[0] == "import-preview: parsed=3 skipped=1 failed=2"
    assert out[1] == "import-preview: new statements=2"
    assert ("import-preview: new account_type=brokerage period=2026-02 parser=broker_y"
            in out)
    assert ("import-preview: new account_type=checking period=2026-02 "
            "parser=bank_x_checking") in out
    assert "import-preview: failed by reason: no_parser=1" in out
    assert "import-preview: failed by reason: parse_error=1" in out
    assert "import-preview: FY2026 missing months filled=1/1" in out


def test_unfilled_gap_counts(real_db, tmp_path, monkeypatch):
    folder = tmp_path / "stm"
    folder.mkdir()
    _fake_import(monkeypatch, [("brokerage", "2026-02", "broker_y")])
    out = gc._import_preview_lines(str(folder))
    assert "import-preview: FY2026 missing months filled=0/1" in out


def test_fuzz_nothing_unsafe_reaches_stdout(real_db, tmp_path, monkeypatch):
    folder = tmp_path / "stm"
    folder.mkdir()
    _fake_import(monkeypatch, [
        ("Jane Doe 4521", "Jane 1234.56", "Jane Doe #1234 xx 99887"),
        ("checking", "2026-0X", "/Users/jane/stmt 123"),
    ])
    out = "\n".join(gc._import_preview_lines(str(folder)))
    for bad in ("Jane", "Doe", "4521", "1234", "#", "99887", "/Users", "xx"):
        assert bad not in out
    assert "import-preview: new statements=2" in out


def test_missing_folder_and_real_db():
    assert gc._import_preview_lines("/nonexistent-dir-xyz") == [
        "import-preview: statements folder not found"]


def test_flag_registered_and_reason_words_fixed(tmp_path):
    assert "--import-preview" in gc._NEW_FLAGS
    bad = tmp_path / "x.pdf"
    bad.write_bytes(b"not a pdf")
    assert gc._failure_reason(bad) in gc._PREVIEW_REASONS
