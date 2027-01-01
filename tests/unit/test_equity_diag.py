"""R-18: equity roll-forward diagnostic. Synthetic data only."""
from __future__ import annotations

import hashlib
import importlib.util
import logging
import os
import re
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, alias: str):
    spec = importlib.util.spec_from_file_location(alias, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def diag():
    return _load("equity_diag", "equity_diag_ut")


def _facts(unexplained="500", **over):
    comp = {name: Decimal("0") for name in (
        "opening_equity", "net_income", "contributions", "distributions",
        "unrealised_market_movement", "expected_closing", "closing_equity")}
    comp.update(unexplained=Decimal(unexplained), unrealised_method="approximate")
    comp.update(over.pop("comp", {}))
    facts = {"comp": comp, "accounts": [], "missing_residual": Decimal("0"),
             "cash_residual": Decimal("0"), "nonbucket_rows": Decimal("0"),
             "opening_from_close": False, "ni_matches": False,
             "brokerage_gap_residual": Decimal("0"), "gaps_bounded": 0, "gaps_unbounded": 0,
             "uncounted_rows": Decimal("0")}
    facts.update(over)
    return facts


@pytest.mark.parametrize("key,flag", [
    ("missing_residual", "unexplained_eq_missing_month_activity"),
    ("cash_residual", "unexplained_eq_cash_residual"),
    ("nonbucket_rows", "unexplained_eq_nonbucket_rows"),
    ("brokerage_gap_residual", "unexplained_eq_brokerage_gap_residual"),
])
def test_residual_flags(diag, key, flag):
    hit = diag.format_lines(2025, _facts(**{key: Decimal("-503")}))  # within 1 percent
    miss = diag.format_lines(2025, _facts(**{key: Decimal("-520")}))
    assert f"FY2025 equity-diag: {flag}=True" in hit
    assert f"FY2025 equity-diag: {flag}=False" in miss


def test_unrealised_components_and_booleans(diag):
    lines = diag.format_lines(2025, _facts(
        "-500", comp={"unrealised_market_movement": Decimal("500.50")},
        opening_from_close=True, ni_matches=True))
    text = "\n".join(lines)
    assert "unexplained_sign=minus within_1=False unrealised_method=approximate" in text
    assert "component=unrealised_market_movement sign=plus eq_unexplained=True" in text
    assert "component=net_income sign=none eq_unexplained=False" in text
    assert "unexplained_eq_unrealised=True" in text
    assert "opening_equity_from_prior_close=True" in text
    assert "ni_matches_1065_book_income=True" in text


def test_nothing_unexplained_matches_nothing(diag):
    text = "\n".join(diag.format_lines(2025, _facts("0.50")))
    assert "within_1=True" in text
    # closure checks compare sums, so they may hold; "explains" booleans may not
    assert not [ln for ln in text.splitlines()
                if "eq_unexplained=True" in ln and "residuals" not in ln]


@pytest.mark.parametrize("base,word", [
    ("100000", "lt1"), ("20000", "lt5"), ("8000", "lt10"), ("-2500", "lt25"),
    ("2000", "ge25"), ("0", "ge25"),
])
def test_share_buckets(diag, base, word):
    text = "\n".join(diag.format_lines(2025, _facts(comp={
        "unrealised_market_movement": Decimal(base), "closing_equity": Decimal(base)})))
    assert f"unexplained_vs_unrealised_pct={word}" in text
    assert f"unexplained_vs_closing_pct={word}" in text


def test_decomposition_lines(diag):
    account = {"type": "checking", "terminal": True, "missing": 0, "txn_months": 1,
               "residual": Decimal("480"), "delta": Decimal("1000"),
               "buckets": {"opex": Decimal("-30"), "transfers": Decimal("600")}}
    text = "\n".join(diag.format_lines(2025, _facts(
        accounts=[account], uncounted_rows=Decimal("20"))))
    assert "account=1 type=checking residual_sign=plus residual_share=ge25" in text
    assert "account=1 bucket=opex sign=minus share=lt5" in text
    assert "account=1 bucket=transfers sign=plus share=ge25" in text
    assert "bucket=payroll" not in text
    assert "sum_residuals_eq_unexplained=False" in text
    assert "uncounted_rows_eq_unexplained=False" in text
    assert "residuals_plus_uncounted_eq_unexplained=True" in text


@pytest.mark.parametrize("code,transfer,name", [
    ("4021", False, "revenue"), ("5010", False, "opex"), ("5040", False, "payroll"),
    ("5055", False, "taxes"), ("5070", False, "trades"), ("5010", True, "transfers"),
    ("3040", False, "equity"), ("", False, "other"),
])
def test_row_bucket(diag, code, transfer, name):
    assert diag._row_bucket(code, transfer) == name


@pytest.mark.parametrize("fails", [False, True])
def test_after_reimport_uses_a_copy(diag, db, monkeypatch, fails):
    from ledger_agent.core import api

    seen = []

    def fake_reimport(paths, *, dry_run, db_path, backup_dir):
        seen.append((paths, dry_run, Path(db_path), Path(backup_dir)))
        if fails:
            raise RuntimeError("synthetic")

    monkeypatch.setattr(api, "reimport_statements", fake_reimport)
    monkeypatch.setattr(diag, "_gather", lambda fy: {"comp": None})
    monkeypatch.setattr(api, "_entity_and_periods",
                        lambda fy: (SimpleNamespace(id="synthetic"), []))
    monkeypatch.setattr(api, "_confirm_transfer_candidates", lambda entity_id: 2)
    env = os.environ["FI_DB_PATH"]
    lines = diag.diagnose(db, 2025, ("roots",))

    (paths, dry_run, target, backup), = seen
    assert paths == ["roots"] and dry_run is False
    assert target != Path(db) and backup.parent == target.parent
    assert os.environ["FI_DB_PATH"] == env
    head = "FY2025 equity-diag:"
    after = [f"{head} after_reimport unavailable (RuntimeError)"] if fails else [
        f"{head} after_reimport status=not_applicable",
        f"{head} after_reimport_paired newly_flagged=2",
        f"{head} after_reimport_paired status=not_applicable"]
    assert lines == [f"{head} status=not_applicable", *after]


def test_uncounted_classes_and_hints(diag, make_transaction):
    from ledger_agent.core.models import TransactionType

    def row(acct, amount, desc="x", code="9000", transfer=True, tags=()):
        t = make_transaction(account_id=acct, amount=amount, description=desc,
                             coa_code=code)
        t.is_transfer, t.tags = transfer, list(tags)
        t.transaction_type = TransactionType.DEBIT
        return t

    rows_in = [
        row("a", "-50"), row("b", "50"),  # a pair
        row("a", "-300", "Zelle payment"),
        row("a", "-200", "to x1111"),  # redaction: allow
        row("b", "70", "from x2222"),  # redaction: allow
        row("b", "-1", "misc"),
        row("a", "-4", code="1500", transfer=False),
        row("a", "-5", code="9999", transfer=False),
        row("a", "-6", code="9999", transfer=False, tags=["owner_draw_candidate"]),
    ]
    rows = diag._classify_uncounted(rows_in, rows_in, {"1111"})
    text = "\n".join(diag.format_lines(2025, _facts("-431", uncounted=rows)))

    assert "class=transfer_paired n=2 sign=none share=lt1 eq_unexplained=False" in text
    assert "class=transfer_unpaired n=4 sign=minus share=ge25 eq_unexplained=True" in text
    assert "unpaired_transfers_eq_unexplained=True" in text
    assert "transfer_paired_net_zero=True" in text
    assert "class=1xxx n=1" in text and "class=9999 n=1" in text
    assert "uncounted code=1500 n=1 out=1 in=0" in text
    assert "class=owner_draw_candidate n=1" in text and "class=2xxx n=0" in text
    assert "direction=out n=3" in text and "direction=in n=1" in text
    for hint in ("own_last4_in_db", "last4_not_in_db", "partner_word", "none"):
        assert f"counterparty_hint={hint} n=1" in text
    assert "1111" not in text and "Zelle" not in text


def test_gap_spans(diag):
    have = ["2024-12", "2025-01", "2025-04", "2025-06"]
    assert diag._gap_spans(2025, [2, 3, 5, 9], have) == (
        [("2025-01", "2025-04"), ("2025-04", "2025-06")], 1)


def test_brokerage_gap_on_temp_db(diag, db, make_entity, make_account, make_transaction):
    from ledger_agent.core.database import (
        AccountRepo,
        EntityRepo,
        SnapshotRepo,
        TransactionRepo,
    )
    from ledger_agent.core.models import AccountSnapshot, AccountType

    entity = make_entity()
    EntityRepo.upsert(entity)
    acct = make_account(entity_id=entity.id, name="Brokerage",
                        account_type=AccountType.BROKERAGE)
    AccountRepo.upsert(acct)
    for period in ["2024-12"] + [f"2025-{m:02d}" for m in range(1, 13) if m not in (5, 6)]:
        SnapshotRepo.upsert(AccountSnapshot(
            account_id=acct.id, statement_period=period, ending_balance=Decimal("1000")))
    txn = make_transaction(account_id=acct.id, date_str="2025-12-10", amount="7",
                           coa_code="4021")
    txn.statement_period = "2025-12"
    TransactionRepo.bulk_insert([txn])
    text = "\n".join(diag.diagnose(db, 2025))
    assert "missing_months=2" in text
    assert "brokerage_gaps_bounded=1 brokerage_gaps_unbounded=0" in text
    assert "unexplained_eq_brokerage_gap_residual=False" in text
    assert "account=1 unrealised_cost_basis_available=False" in text


def test_not_applicable(diag):
    assert diag.format_lines(2025, {"comp": None}) == [
        "FY2025 equity-diag: status=not_applicable"]


def test_end_to_end_on_temp_db(diag, db, make_entity, make_account, make_transaction):
    from ledger_agent.core.database import (
        AccountRepo,
        EntityRepo,
        SnapshotRepo,
        TransactionRepo,
    )
    from ledger_agent.core.models import AccountSnapshot

    entity = make_entity()
    EntityRepo.upsert(entity)
    acct = make_account(entity_id=entity.id)
    AccountRepo.upsert(acct)
    for period, bal in (("2024-12", "1000"), ("2025-12", "1700")):
        SnapshotRepo.upsert(AccountSnapshot(
            account_id=acct.id, statement_period=period, ending_balance=Decimal(bal)))
    txn = make_transaction(account_id=acct.id, date_str="2025-12-10", amount="200",
                           coa_code="3010")
    txn.statement_period = "2025-12"
    TransactionRepo.bulk_insert([txn])

    before = hashlib.sha256(Path(db).read_bytes()).hexdigest()
    env = os.environ["FI_DB_PATH"]
    lines = diag.diagnose(db, 2025, ())
    text = "\n".join(lines)

    assert os.environ["FI_DB_PATH"] == env
    assert hashlib.sha256(Path(db).read_bytes()).hexdigest() == before
    assert "account=1 type=checking terminal_period_is_year_end=True" in text
    assert "missing_months=11 txn_months=1" in text
    assert "account=1 type=checking residual_sign=plus" in text
    assert "account=1 bucket=equity sign=plus" in text
    assert "uncounted class=transfer_unpaired n=0" in text
    assert "residuals_plus_uncounted_eq_unexplained=True" in text
    assert "unexplained_eq_missing_month_activity=True" in text
    assert "opening_equity_from_prior_close=True" in text
    previous = logging.root.manager.disable  # goal_check disables logging on import
    try:
        gc = _load("goal_check", "gc_equity_ut")
    finally:
        logging.disable(previous)
    assert all(gc._DIAG_LINE.fullmatch(ln) for ln in lines)
    for amount in ("1000", "1700", "200", "500"):
        assert not re.search(rf"\b{amount}\b", text)
