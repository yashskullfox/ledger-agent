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
from ledger_agent.core.database import AccountRepo, EntityRepo, TransactionRepo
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
    from ledger_agent.core.database import get_conn
    with get_conn() as conn:
        aid = conn.execute("SELECT account_id FROM transactions LIMIT 1").fetchone()[0]
    txs = []
    for i, code in enumerate(["5021", "5045", "4020", "5999", "9999", "", "4010", "5050",
                              "5010"]):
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
        "FY2025 coding: transactions=10 transfers=1 trades=1 opex=1 payroll=1 taxes=1 "
        "owner_draws=1 revenue=1 review=1 suspense=1 unclassified=1 auto_coded_pct=90")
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
    assert "9.99" not in out
