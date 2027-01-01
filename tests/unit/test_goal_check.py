"""G-02: scripts/goal_check.py owner-script modes, allowlists and .env loading.

Synthetic data only (temp DB / temp folders).
"""
from __future__ import annotations

import hashlib
import importlib.util
import logging
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from ledger_agent.core import config as cfg
from ledger_agent.core.database import (
    AccountRepo,
    EntityRepo,
    ImportRegistry,
    TransactionRepo,
    get_conn,
)
from ledger_agent.core.intelligence import memory as memory_mod
from ledger_agent.core.models import Account, AccountType, Entity, Transaction, TransactionType

ROOT = Path(__file__).resolve().parents[2]


def _load():
    prev = logging.root.manager.disable  # goal_check disables logging at import
    spec = importlib.util.spec_from_file_location("goal_check_under_test",
                                                  ROOT / "scripts" / "goal_check.py")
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
    for k in ("FI_AI_BACKEND", "FI_AI_ESCALATE_UNMATCHED", "FI_AI_EGRESS_MODE"):
        monkeypatch.setenv(k, "x")  # registered so monkeypatch restores them afterwards


@pytest.fixture
def seeded(db):
    ent = Entity(name="ENTITY_A", entity_type="llc", state="XX")
    EntityRepo.upsert(ent)
    acct = Account(entity_id=ent.id, name="chk", institution="BANK_X",
                   account_type=AccountType.CHECKING, account_number_masked="1111")
    AccountRepo.upsert(acct)
    tx = Transaction(
        account_id=acct.id, date=date(2025, 3, 1), description="Widget supplier invoice",
        amount=Decimal("-50"), transaction_type=TransactionType.DEBIT,
        statement_period="2025-03", coa_code="9000", coa_name="Inter-Account Transfer",
        is_transfer=True)
    TransactionRepo.bulk_insert([tx])
    TransactionRepo.update_coa_with_meta(tx.id, "9000", "Inter-Account Transfer", "0.9", 0.0,
                                         is_transfer=True)
    return db


def test_force_local_ai_sets_env_and_confirms(monkeypatch):
    monkeypatch.setattr(cfg, "AI_BACKEND", "local")
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "mock")
    assert gc._force_local_ai() is True
    import os
    assert os.environ["FI_AI_BACKEND"] == "local"
    assert os.environ["FI_AI_ESCALATE_UNMATCHED"] == "0"
    assert os.environ["FI_AI_EGRESS_MODE"] == "mock"


def test_refuses_when_local_cannot_be_forced(monkeypatch, capsys):
    monkeypatch.setattr(cfg, "AI_BACKEND", "openai")
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "mock")
    assert gc.main(["--tieout", "2025"]) == 2
    assert capsys.readouterr().out.strip() == "refused: could not force the local AI backend"
    monkeypatch.setattr(cfg, "AI_BACKEND", "local")
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "redact")
    assert gc.main(["--reclassify", "2025"]) == 2


def test_reclassify_allowlist_drops_name_and_amount_lines():
    lines = [
        "reclassify_existing (C-20): DRY RUN, no writes",
        "rows in scope: 12",
        "  9000->6100: 3",
        "  -->3040: 1",
        "  9000->Jane Doe: 3",
        "  9000->6100: 12.5",
        "note: Acme Widgets total $1,234",
        "post_import: confirmed=1, linked=0, reconciled=2, unmatched=3",
        "would change: 4",
        "reclassify_existing (C-20): APPLIED",
        "backup created: /tmp/x.db",
    ]
    kept, dropped = gc._allow(lines, gc.RECLASSIFY_ALLOW)
    assert kept == [
        "reclassify_existing (C-20): DRY RUN, no writes", "rows in scope: 12",
        "9000->6100: 3", "-->3040: 1", "post_import: confirmed=1, linked=0, reconciled=2, unmatched=3",
        "would change: 4",
    ]
    assert "9000->Jane Doe: 3" not in kept and "9000->6100: 12.5" not in kept
    assert all("Acme" not in k and "$" not in k for k in kept)
    assert dropped >= 5


def test_owner_draw_allowlist_and_mode(monkeypatch, tmp_path, capsys):
    def fake_run(folder, out):
        print("statements imported=2 skipped=1 failed=0", file=out)
        print("outgoing_brokerage_transfers=5", file=out)
        print("matched_owner_draw_list=Jane Doe", file=out)
        print("reference_an_account=12.50", file=out)
        print("error: ACME Corp failed", file=out)
        return 0

    monkeypatch.setattr(cfg, "AI_BACKEND", "local")
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "mock")
    monkeypatch.setattr(gc, "_load_script", lambda name: SimpleNamespace(run=fake_run))
    assert gc.main(["--owner-draws", str(tmp_path)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "owner-draws: statements imported=2 skipped=1 failed=0",
        "owner-draws: outgoing_brokerage_transfers=5",
        "owner-draws: dropped=3",
    ]


def test_tieout_line_shapes(monkeypatch, capsys):
    breaks = [{"account_type": "checking", "period": "2025-03", "parser_id": "bank_x",
               "txn_count": 4, "sign": "-"},
              {"account_type": "Jane Doe", "period": "Acme", "parser_id": "a b $9",
               "txn_count": 1, "sign": "+"}]
    fake = SimpleNamespace(find_breaks=lambda db, fy: (breaks, {"checked": 5, "ties": 3,
                                                                "breaks": 2}))
    monkeypatch.setattr(cfg, "AI_BACKEND", "local")
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "mock")
    monkeypatch.setattr(gc, "_load_script", lambda name: fake)
    assert gc.main(["--tieout", "2025"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "FY2025 tieout: checked=5 ties=3 breaks=2"
    assert out[1] == ("FY2025 tieout break: account_type=checking period=2025-03 "
                      "parser=bank_x txns=4 sign=-")
    assert out[2] == ("FY2025 tieout break: account_type=? period=? parser=? "
                      "txns=1 sign=+")


def test_reclassify_is_dry_run_and_leaves_db_identical(seeded, monkeypatch, capsys):
    monkeypatch.setattr(cfg, "AI_BACKEND", "local")
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "mock")
    before = hashlib.sha256(Path(seeded).read_bytes()).hexdigest()
    assert gc.main(["--reclassify", "2025", "--include-unversioned"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert hashlib.sha256(Path(seeded).read_bytes()).hexdigest() == before
    assert "FY2025 reclassify: reclassify_existing (C-20): DRY RUN, no writes" in out
    assert out[-1] == "FY2025 reclassify: dropped=0"
    body = Path(gc.__file__).read_text().split("def _reclassify_lines")[1].split(
        "def _owner_draw_lines")[0]
    assert "apply=True" not in body and "--apply" not in body


def test_dotenv_never_overrides_existing_env(tmp_path, monkeypatch):
    pytest.importorskip("dotenv")
    (tmp_path / ".env").write_text("GC_TEST_KEEP=from_file\nGC_TEST_NEW=from_file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GC_TEST_KEEP", "from_env")
    monkeypatch.delenv("GC_TEST_NEW", raising=False)
    try:
        gc._load_dotenv(repo_root=tmp_path)
        import os
        assert os.environ["GC_TEST_KEEP"] == "from_env"
        assert os.environ["GC_TEST_NEW"] == "from_file"
    finally:
        import os
        os.environ.pop("GC_TEST_NEW", None)


# ---- G-04: default-mode goal 3 / goal 6 lines --------------------------------------------
import re as _re  # noqa: E402

_NO_AMOUNT = _re.compile(r"\d+\.\d|\$|,\d{3}")


def test_balance_line_true_false_and_error():
    ok = SimpleNamespace(generate_balance_sheet=lambda fy: SimpleNamespace(
        total_assets=Decimal("100.50"), total_liabilities=Decimal("40"),
        total_equity=Decimal("60")))
    assert gc._balance_line(ok, 2025) == "FY2025 balance sheet: balances=True"
    bad = SimpleNamespace(generate_balance_sheet=lambda fy: SimpleNamespace(
        total_assets=Decimal("500"), total_liabilities=Decimal("40"),
        total_equity=Decimal("60")))
    assert gc._balance_line(bad, 2025) == "FY2025 balance sheet: balances=False"

    def boom(fy):
        raise ValueError("Acme 1,234.56")
    line = gc._balance_line(SimpleNamespace(generate_balance_sheet=boom), 2025)
    assert line == "FY2025 balance sheet: unavailable (ValueError)"


def _est(basis, through, missing):
    return SimpleNamespace(pte_estimate=lambda fy: SimpleNamespace(
        basis=basis, through_period=through, missing_statements=missing,
        net_income=Decimal("1234.56")))


def test_tax_line_qtd_and_full_year():
    today = date(2026, 6, 1)
    q = gc._tax_line(_est("quarter_to_date", "2026-03", {"a": [4]}), 2026, today)
    assert q == ("FY2026 tax: basis=qtd through=2026-03 coverage_complete=False "
                 "basis_matches_coverage=True")
    f = gc._tax_line(_est("full_year", None, {}), 2025, today)
    assert f == ("FY2025 tax: basis=full_year through=2025-12 coverage_complete=True "
                 "basis_matches_coverage=True")
    # full-year basis while coverage is incomplete -> mismatch
    m = gc._tax_line(_est("full_year", None, {"a": [4]}), 2025, today)
    assert m.endswith("basis_matches_coverage=False")
    # full-year basis for a year not over -> mismatch
    assert gc._tax_line(_est("full_year", None, {}), 2026, today).endswith(
        "basis_matches_coverage=False")
    # hostile through value is not echoed
    assert "through=?" in gc._tax_line(_est("quarter_to_date", "Acme <script>", {"a": [1]}),
                                       2026, today)


def test_coding_line_counts(seeded):
    with get_conn() as conn:
        aid = conn.execute("SELECT account_id FROM transactions LIMIT 1").fetchone()[0]
    txs = []
    for i, code in enumerate(["5021", "5045", "4020", "5999", "9999", "", "4010", "5050",
                              "5010", "5040"]):
        t = Transaction(account_id=aid, date=date(2025, 4, 1), description=f"row {i}",
                        amount=Decimal("-5"), transaction_type=TransactionType.DEBIT,
                        statement_period="2025-04")
        txs.append((t, code))
    TransactionRepo.bulk_insert([t for t, _ in txs])
    for t, code in txs:
        if code:
            TransactionRepo.update_coa_with_meta(t.id, code, "n", "0.9", 0.0)
    line = gc._coding_line(2025)
    assert line == (
        "FY2025 coding: transactions=11 transfers=1 trades=1 opex=1 payroll=1 payroll_tax=1 "
        "taxes=1 owner_draws=1 revenue=1 review=1 suspense=1 unclassified=1 auto_coded_pct=90")
    assert gc._coding_line(2030).startswith("FY2030 coding: transactions=0 ")
    assert not _NO_AMOUNT.search(line)


def test_default_main_prints_new_lines_without_amounts(db, monkeypatch, capsys):
    from ledger_agent.core import api
    monkeypatch.setattr(api, "audit_year", lambda fy: {"status": "ok", "checks": []})
    monkeypatch.setattr(api, "generate_form_1065", lambda fy, allow_partial=True: SimpleNamespace(
        deduction_lines={}, other_deductions_detail={}, total_deductions=Decimal("0")))
    monkeypatch.setattr(api, "generate_balance_sheet", lambda fy: SimpleNamespace(
        total_assets=Decimal("9.99"), total_liabilities=Decimal("0"),
        total_equity=Decimal("9.99")))
    monkeypatch.setattr(api, "pte_estimate", lambda fy: SimpleNamespace(
        basis="full_year", through_period=None, missing_statements={}))
    prev = logging.root.manager.disable
    try:
        assert gc.main(["2025"]) == 0
    finally:
        logging.disable(prev)
    out = capsys.readouterr().out
    assert "FY2025 balance sheet: balances=True" in out
    assert "FY2025 tax: basis=full_year" in out
    assert "FY2025 coding: transactions=" in out
    assert "FY2025 missing statements: " in out
    assert "9.99" not in out


def test_named_diag_wiring(monkeypatch):
    """--diag NAME YEAR: unknown names refused; lines outside the charset are dropped."""
    import types

    gc = _load()
    assert gc._named_diag_lines("nope", 2026)[0].startswith("diag: unknown name")

    def diagnose(db_path, fy, pdf_roots):
        return [f"FY{fy} equity-diag: ok=True", "bad | line"]

    monkeypatch.setattr(gc, "_load_script", lambda name: types.SimpleNamespace(diagnose=diagnose))
    assert gc._named_diag_lines("equity", 2026) == ["FY2026 equity-diag: ok=True",
                                                    "FY2026 equity-diag: dropped=1"]
    assert "--diag" in gc._NEW_FLAGS


# ---- G-05: missing-statement list --------------------------------------------------------
def _account(entity_id, name, kind, masked, parser_id, months):
    acct = Account(entity_id=entity_id, name=name, institution="BANK_X",
                   account_type=kind, account_number_masked=masked)
    AccountRepo.upsert(acct)
    for m in months:
        period = f"2025-{m:02d}"
        TransactionRepo.bulk_insert([Transaction(
            account_id=acct.id, date=date(2025, m, 1), description="Widget invoice",
            amount=Decimal("-5"), transaction_type=TransactionType.DEBIT,
            statement_period=period)])
        ImportRegistry.record(f"{name}-{m}.pdf", parser_id, acct.id, period)


def _entity():
    ent = Entity(name="ENTITY_A", entity_type="llc", state="XX")
    EntityRepo.upsert(ent)
    return ent


def test_gap_lines_list_and_limit(db):
    from ledger_agent.core import api
    ent = _entity()
    _account(ent.id, "PARTNER_1 chk", AccountType.CHECKING, "1111", "bank_x_checking",
             range(1, 7))
    _account(ent.id, "PARTNER_2 sav", AccountType.SAVINGS, "2222", "bank_x_savings",
             [1, 4, 6])
    lines = gc._gap_lines(api, 2025)
    missing = ("FY2025 missing statements: account_type=savings parser=bank_x_savings "
               "periods=2025-02,2025-03,2025-05")
    assert lines == [
        missing,
        "FY2025 tax: through_limited_by=savings 2025-02",
    ]
    text = "\n".join(lines)
    assert not any(w in text for w in ("PARTNER", "ENTITY", "BANK_X", "1111", "2222", "Widget"))


def test_gap_lines_none_when_complete(db):
    from ledger_agent.core import api
    ent = _entity()
    _account(ent.id, "chk", AccountType.CHECKING, "1111", "bank_x_checking", range(1, 4))
    assert gc._gap_lines(api, 2025) == ["FY2025 missing statements: none",
                                        "FY2025 not imported yet: from 2025-04"]
    _account(ent.id, "sav", AccountType.SAVINGS, "2222", "bank_x_savings", range(1, 13))
    _account(ent.id, "chk", AccountType.CHECKING, "1111", "bank_x_checking", range(4, 13))
    assert gc._not_imported_yet(api, 2025) == []


def test_gap_lines_january_missing_and_unsafe_values(db):
    from ledger_agent.core import api
    ent = _entity()
    _account(ent.id, "a", AccountType.CHECKING, "1111", "bank_x_checking", [1, 2])
    _account(ent.id, "b", AccountType.SAVINGS, "2222", "Jane Doe $9", [2])
    # account b was open in an earlier year, so January 2025 is a gap
    with get_conn() as conn:
        aid = conn.execute("SELECT id FROM accounts WHERE name='b'").fetchone()[0]
    TransactionRepo.bulk_insert([Transaction(
        account_id=aid, date=date(2024, 12, 1), description="old", amount=Decimal("-1"),
        transaction_type=TransactionType.DEBIT, statement_period="2024-12")])
    assert gc._gap_lines(api, 2025) == [
        "FY2025 missing statements: account_type=savings parser=? periods=2025-01",
        "FY2025 tax: through_limited_by=savings 2025-01",
    ]


def test_gap_lines_unavailable(db):
    from ledger_agent.core import api
    assert gc._gap_lines(api, 2025) == ["FY2025 missing statements: unavailable (ValueError)"]
    _entity()
    assert gc._gap_lines(api, 2025) == ["FY2025 missing statements: unavailable (no data)"]


def test_equity_lines_report_classes_not_amounts():
    """R-20: the equity line carries class names and row counts only, never amounts."""
    gc = _load()
    warn = {"checks": [{"name": "equity_rollforward", "status": "warn", "details": [
        {"unexplained": "-123.45", "explained_by_uncounted": True},
        {"kind": "uncounted", "class": "transfer_unpaired", "rows": 2, "amount": "-123.45"},
        {"kind": "uncounted", "class": "Bad Class!", "rows": 1, "amount": "1.00"},
    ]}]}
    (line,) = gc._equity_lines(warn, 2026)
    assert line == "FY2026 equity: explained_by_uncounted=True classes=transfer_unpaired:2"
    assert "123" not in line
    passing = {"checks": [{"name": "equity_rollforward", "status": "pass",
                           "details": [{"unexplained": "0"}]}]}
    assert gc._equity_lines(passing, 2026) == []
    assert gc._equity_lines({"checks": []}, 2026) == []


def test_transfer_triage_flags_legs_near_a_missing_statement(seeded):
    """An unmatched leg in a month where another own account has no statement is counted
    apart (its other leg may be in the missing statement); counts only."""
    from ledger_agent.core import api

    gc = _load()
    with get_conn() as conn:
        ent_id = conn.execute("SELECT entity_id FROM accounts LIMIT 1").fetchone()[0]
        conn.execute("UPDATE transactions SET transaction_type='transfer_out'")
    brk = Account(entity_id=ent_id, name="brk", institution="BROKER_Y",
                  account_type=AccountType.BROKERAGE, account_number_masked="2222")
    AccountRepo.upsert(brk)
    rows = [Transaction(account_id=brk.id, date=date(2025, m, 10), description=f"div {m}",
                        amount=Decimal("1"), transaction_type=TransactionType.CREDIT,
                        statement_period=f"2025-{m:02d}") for m in (2, 4)]
    TransactionRepo.bulk_insert(rows)  # brokerage has 2025-02 and 2025-04, not 2025-03
    lines = gc._transfer_triage(api, 2025)
    text = "\n".join(lines)
    assert "FY2025 transfers: unmatched legs=1" in text
    assert ("FY2025 transfers: no opposite leg, near a month another own account has no "
            "statement: 1") in text
    assert "50" not in text and "1111" not in text and "2222" not in text


def test_transfer_triage_counts_same_account_reversals(seeded):
    """C-27: a flagged same-account in/out pair is a reversal pair, not two unmatched legs;
    the triage prints the audit's reversal count (counts only)."""
    from ledger_agent.core import api

    gc = _load()
    with get_conn() as conn:
        aid = conn.execute("SELECT account_id FROM transactions LIMIT 1").fetchone()[0]
        conn.execute("UPDATE transactions SET transaction_type='transfer_out'")
    back = Transaction(account_id=aid, date=date(2025, 3, 3), description="returned",
                       amount=Decimal("50"), transaction_type=TransactionType.TRANSFER_IN,
                       statement_period="2025-03", is_transfer=True)
    TransactionRepo.bulk_insert([back])
    TransactionRepo.update_coa_with_meta(back.id, "9000", "Inter-Account Transfer", "0.9", 0.0,
                                         is_transfer=True)
    text = "\n".join(gc._transfer_triage(api, 2025))
    # C-27: the audit reports the pair as a reversal, not as unmatched legs
    assert "FY2025 transfers: unmatched legs=0" in text
    assert "FY2025 transfers: same-account reversal pairs (C-27)=1" in text
    assert "50" not in text


def test_cash_coded_preview_counts_only(seeded, monkeypatch):
    """--cash-coded: the D8 / C-11 dry run through the allowlist; real DB never written."""
    with get_conn() as conn:
        aid = conn.execute("SELECT account_id FROM transactions LIMIT 1").fetchone()[0]
    t = Transaction(account_id=aid, date=date(2025, 3, 5), description="Widget customer payment",
                    amount=Decimal("75"), transaction_type=TransactionType.CREDIT,
                    statement_period="2025-03")
    TransactionRepo.bulk_insert([t])
    TransactionRepo.update_coa_with_meta(t.id, "1000", "Cash", "0.9", 0.0)
    gc = _load()
    assert "--cash-coded" in gc._NEW_FLAGS
    before = hashlib.sha256(Path(cfg.DB_PATH).read_bytes()).hexdigest() \
        if Path(cfg.DB_PATH).is_file() else None
    lines = gc._cash_coded_lines()
    text = "\n".join(lines)
    assert lines[0] == "cash-coded: reclassify_cash_coded (C-11): DRY RUN, no writes"
    assert "cash-coded: balance-sheet coded, non-transfer rows: 1" in text
    assert "cash-coded: dropped=0" in text
    assert "75" not in text and "Widget" not in text
    if before is not None:
        assert hashlib.sha256(Path(cfg.DB_PATH).read_bytes()).hexdigest() == before
