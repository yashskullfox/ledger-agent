"""R-15: api.reimport_statements / scripts/reimport_statements.py.  Synthetic data only."""
from __future__ import annotations

import hashlib
import importlib.util
import json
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
    SnapshotRepo,
    TransactionRepo,
)
from ledger_agent.core.intelligence import memory as memory_mod
from ledger_agent.core.models import (
    Account,
    AccountSnapshot,
    AccountType,
    Entity,
    ParsedStatement,
    StatementType,
    Transaction,
    TransactionType,
)
from ledger_agent.core.parsers.base import BaseStatementParser
from ledger_agent.core.parsers.registry import ParserRegistry

ROOT = Path(__file__).resolve().parents[2]
PERIOD = "2025-03"


def _load(name):
    prev = logging.root.manager.disable
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    finally:
        logging.disable(prev)
    return mod


script = _load("reimport_statements")
gc = _load("goal_check")


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    mem = memory_mod.ClassificationMemory(tmp_path / "mem.json")
    mem._rules = []
    monkeypatch.setattr(memory_mod, "_memory", mem)


def _tx(acct, desc, amt, day):
    return Transaction(account_id=acct.id, date=date(2025, 3, day), description=desc,
                       amount=Decimal(amt), transaction_type=TransactionType.CREDIT
                       if Decimal(amt) > 0 else TransactionType.DEBIT, statement_period=PERIOD)


class _Fake:
    PARSER_ID = "fake_parser"
    rows: list = []
    closing = "100"
    codes: dict = {}
    tags: dict = {}

    @classmethod
    def can_parse(cls, text):
        return True

    def parse(self, path):
        txns = [_tx(Account(entity_id="", name="", institution="", account_type=AccountType.CHECKING,
                            account_number_masked="9999"), d, a, day) for d, a, day in self.rows]
        for t in txns:
            t.coa_code = self.codes.get(t.description, "")
            t.tags = list(self.tags.get(t.description, []))
        return ParsedStatement(
            parser_id="fake_parser", statement_type=StatementType.BANK_CHECKING,
            institution="BANK_X", account_number_masked="9999", statement_period=PERIOD,
            entity_name="ENTITY_A", transactions=txns,
            snapshot=AccountSnapshot(account_id="", statement_period=PERIOD,
                                     ending_balance=Decimal(self.closing),
                                     beginning_balance=Decimal("0")))


@pytest.fixture
def world(db, tmp_path, monkeypatch):
    ent = Entity(name="ENTITY_A", entity_type="llc", state="XX")
    EntityRepo.upsert(ent)
    acct = Account(entity_id=ent.id, name="chk", institution="BANK_X",
                   account_type=AccountType.CHECKING, account_number_masked="9999")
    AccountRepo.upsert(acct)
    old = [_tx(acct, "Widget Supplier  Invoice", "-20", 3), _tx(acct, "Stale row", "-7", 4),
           _tx(acct, "Deposit", "120", 5)]
    TransactionRepo.bulk_insert(old)
    TransactionRepo.update_coa_with_meta(old[0].id, "5100", "Hand coded", "", 0.0)
    TransactionRepo.update_coa_with_meta(old[2].id, "4010", "Sales", "1.0", 0.9)
    SnapshotRepo.upsert(AccountSnapshot(account_id=acct.id, statement_period=PERIOD,
                                        ending_balance=Decimal("0"),
                                        beginning_balance=Decimal("0")))
    ImportRegistry.record("old.pdf", "fake_parser", acct.id, PERIOD)
    _Fake.rows = [("widget supplier invoice", "-20", 3), ("Deposit", "120", 5),
                  ("New row", "0", 6)]
    _Fake.closing = "100"
    _Fake.codes = {}
    _Fake.tags = {}
    monkeypatch.setattr(BaseStatementParser, "extract_text", staticmethod(lambda p: "x"))
    monkeypatch.setattr(ParserRegistry, "detect", classmethod(lambda c, t: _Fake))
    pdf = tmp_path / "stm" / "a.pdf"
    pdf.parent.mkdir()
    pdf.write_bytes(b"x")
    return db, acct, pdf


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _rows(db):
    c = sqlite3.connect(db)
    try:
        return c.execute("SELECT description, amount, coa_code FROM transactions"
                         " ORDER BY date, description").fetchall()
    finally:
        c.close()


def test_dry_run_leaves_db_unchanged_and_reports(world):
    db, _acct, pdf = world
    before = _sha(db)
    res = api.reimport_statements([pdf], dry_run=True, db_path=db)
    assert _sha(db) == before
    assert not res["applied"] and not res["backup_created"]
    st = res["statements"][0]
    assert st["status"] == "ok"
    assert (st["removed"], st["added"], st["codes_restored"]) == (3, 3, 2)
    assert (st["unmatched_old"], st["unmatched_new"]) == (1, 1)
    assert st["codes_restored_fallback"] == 0 and st["lost_specific"] == 0
    assert (st["parser"], st["period"]) == ("fake_parser", PERIOD)
    assert st["tieout_before"] is False and st["tieout_after"] is True


def test_apply_replaces_rows_and_keeps_manual_codes(world, tmp_path):
    db, _acct, pdf = world
    res = api.reimport_statements([pdf], dry_run=False, db_path=db, backup_dir=tmp_path / "bk")
    assert res["applied"] and res["backup_created"]
    rows = {r[0]: r for r in _rows(db)}
    assert "Stale row" not in rows and "New row" in rows
    assert rows["widget supplier invoice"][2] == "5100"  # manual code survived
    assert rows["Deposit"][2] == "4010"
    c = sqlite3.connect(db)
    try:
        assert c.execute("SELECT COUNT(*) FROM imported_statements").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM account_snapshots").fetchone()[0] == 1
    finally:
        c.close()


def test_idempotent(world, tmp_path):
    db, _acct, pdf = world
    api.reimport_statements([pdf], dry_run=False, db_path=db, backup_dir=tmp_path / "bk")
    first = _rows(db)
    res = api.reimport_statements([pdf], dry_run=False, db_path=db, backup_dir=tmp_path / "bk")
    assert _rows(db) == first
    t = res["totals"]
    assert (t["removed"], t["added"], t["unmatched_old"], t["unmatched_new"]) == (3, 3, 0, 0)


def test_never_demotes_specific_code(world, tmp_path):
    db, acct, pdf = world
    c = sqlite3.connect(db)
    c.execute("UPDATE transactions SET coa_code='9999' WHERE description='Deposit'")
    _Fake.codes = {"Deposit": "4010"}
    c.commit()
    c.close()
    api.reimport_statements([pdf], dry_run=False, db_path=db, backup_dir=tmp_path / "bk")
    rows = {r[0]: r for r in _rows(db)}
    assert rows["Deposit"][2] == "4010"  # an old review code never overwrites a specific one


def test_not_imported_statement_left_alone(world):
    db, acct, pdf = world
    c = sqlite3.connect(db)
    c.execute("DELETE FROM imported_statements")
    c.commit()
    c.close()
    before = _rows(db)
    res = api.reimport_statements([pdf], dry_run=False, db_path=db, backup_dir=pdf.parent / "b")
    assert res["statements"][0]["status"] == "not_imported"
    assert _rows(db) == before


def test_report_and_goal_check_lines_have_no_amounts(world, monkeypatch):
    db, _acct, pdf = world
    monkeypatch.setattr("ledger_agent.core.database._resolve_db_path",
                        lambda p=None: Path(db))
    lines = gc._reimport_preview_lines(str(pdf.parent))
    text = "\n".join(lines)
    assert lines[0] == "reimport-preview: reimport_statements (R-15): DRY RUN, no writes"
    assert "tieout_after=true" in text and "dropped=0" in text
    for bad in ("120", "-20", "Widget", "Deposit", "9999", "ENTITY", "BANK_X"):
        assert bad not in text


def test_flag_registered():
    assert "--reimport-preview" in gc._NEW_FLAGS
    assert gc._reimport_preview_lines("/nonexistent-dir-xyz") == [
        "reimport-preview: statements folder not found"]
    assert script.format_report({"applied": False, "statements": [], "totals": {
        k: 0 for k in ("removed", "added", "codes_restored", "codes_restored_fallback",
                       "unmatched_old", "unmatched_new", "lost_specific")}}).startswith("reimport_statements (R-15)")


def test_fallback_pairs_unique_date_amount_only(world):
    db, _acct, pdf = world
    # "Deposit" is renamed (unique on date+amount) -> fallback; "Stale row" has no twin
    _Fake.rows = [("widget supplier invoice", "-20", 3), ("Deposit renamed", "120", 5)]
    res = api.reimport_statements([pdf], dry_run=True, db_path=db)
    st = res["statements"][0]
    assert (st["codes_restored"], st["codes_restored_fallback"]) == (1, 1)
    assert (st["unmatched_old"], st["unmatched_new"], st["lost_specific"]) == (1, 0, 0)


def test_fallback_skips_ambiguous_date_amount(world):
    db, acct, pdf = world
    extra = _tx(acct, "Deposit two", "120", 5)
    TransactionRepo.bulk_insert([extra])
    TransactionRepo.update_coa_with_meta(extra.id, "4020", "Other", "1.0", 0.9)
    _Fake.rows = [("widget supplier invoice", "-20", 3), ("Renamed a", "120", 5),
                  ("Renamed b", "120", 5)]
    st = api.reimport_statements([pdf], dry_run=True, db_path=db)["statements"][0]
    assert st["codes_restored_fallback"] == 0
    assert st["unmatched_old"] == 3 and st["unmatched_new"] == 2
    assert st["lost_specific"] == 2  # two coded deposits lost their codes


def test_tieout_not_covered_for_non_bank_accounts(world):
    db, acct, pdf = world
    c = sqlite3.connect(db)
    c.execute("UPDATE accounts SET account_type='brokerage'")
    c.commit()
    c.close()
    st = api.reimport_statements([pdf], dry_run=True, db_path=db)["statements"][0]
    assert st["tieout_before"] is None and st["tieout_after"] is None


def test_preview_reports_audit_after_on_temp_copy(world, monkeypatch):
    import os
    import re

    db, _acct, pdf = world
    monkeypatch.setenv("FI_DB_PATH", str(db))
    before = _sha(Path(db))
    lines = gc._reimport_preview_lines(str(pdf.parent))
    audit = [ln for ln in lines if "audit after" in ln]
    assert len(audit) == 1
    assert re.fullmatch(
        r"reimport-preview: FY2025 audit after: (?:pass|warn|fail) \| .*", audit[0]) \
        or audit[0].startswith("reimport-preview: FY2025 audit after: unavailable (")
    assert not re.search(r"\d+\.\d\d", audit[0])
    assert _sha(Path(db)) == before
    assert os.environ["FI_DB_PATH"] == str(db)


def _trade_world(world, old_tags, new_code, new_tags, *, locked=False, new_row_tags=True):
    """Give the stored "Deposit" row a short-term trade coding, re-import, return it."""
    db, _acct, pdf = world
    c = sqlite3.connect(db)
    c.execute("UPDATE transactions SET coa_code='4010', tags=?, notes='n', is_transfer=1,"
              " classification_lock_at=? WHERE description='Deposit'",
              (json.dumps(old_tags), "2026-01-01" if locked else None))
    c.commit()
    c.close()
    _Fake.codes = {"Deposit": new_code}
    _Fake.tags = {"Deposit": new_tags} if new_row_tags else {}
    return db, pdf


def _deposit(db):
    c = sqlite3.connect(db)
    try:
        code, tags, notes, xfer = c.execute(
            "SELECT coa_code, tags, notes, is_transfer FROM transactions"
            " WHERE description='Deposit'").fetchone()
    finally:
        c.close()
    return code, set(json.loads(tags)), notes, xfer


OLD_TAGS = ["short", "realised", "TICKER_SEC1", "term_unknown", "mine"]


@pytest.mark.parametrize("new_code,term", [("4011", "long"), ("4010", "short")])
def test_reimport_refreshes_trade_term(world, tmp_path, new_code, term):
    db, pdf = _trade_world(world, OLD_TAGS, new_code, [term, "realised", "TICKER_SEC1"])
    res = api.reimport_statements([pdf], dry_run=False, db_path=db, backup_dir=tmp_path / "bk")
    assert _deposit(db) == (new_code, {term, "realised", "TICKER_SEC1", "mine"}, "n", 1)
    assert res["totals"]["trade_terms_refreshed"] == 1
    assert res["trade_term_unknown_after"] == 0
    assert script.format_trade_terms({**res, "applied": False}) == (
        "trade_terms_refreshed=1 trade_term_unknown_after=0")


def test_reimport_keeps_locked_trade(world, tmp_path):
    db, pdf = _trade_world(world, OLD_TAGS, "4011", ["long", "realised", "TICKER_SEC1"],
                           locked=True)
    res = api.reimport_statements([pdf], dry_run=False, db_path=db, backup_dir=tmp_path / "bk")
    assert _deposit(db) == ("4010", set(OLD_TAGS), "n", 1)
    assert res["totals"]["trade_terms_refreshed"] == 0
    assert res["trade_term_unknown_after"] == 1


def test_reimport_keeps_non_trade_row_coding(world, tmp_path):
    db, pdf = _trade_world(world, ["mine"], "4011", [], new_row_tags=False)
    res = api.reimport_statements([pdf], dry_run=False, db_path=db, backup_dir=tmp_path / "bk")
    assert _deposit(db) == ("4010", {"mine"}, "n", 1)
    assert res["totals"]["trade_terms_refreshed"] == 0


def test_preview_chains_reclassify_dry_run(world, monkeypatch):
    """The preview also dry-runs the owner's next step (reclassify) on the re-imported copy:
    counts and an end-state line only, no code transitions, real DB untouched."""
    import re

    db, _acct, pdf = world
    monkeypatch.setenv("FI_DB_PATH", str(db))
    before = _sha(Path(db))
    lines = gc._reimport_preview_lines(str(pdf.parent))
    chained = [ln for ln in lines if " then reclassify: " in ln]
    assert any(re.fullmatch(
        r"reimport-preview: FY2025 then reclassify: end state: status=(?:pass|warn|fail) "
        r"transfer_matching=\S+ unmatched_legs=\d+", ln) for ln in chained), chained
    assert not any("->" in ln and "is_transfer" not in ln for ln in chained)
    assert _sha(Path(db)) == before
