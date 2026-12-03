"""P-18: no cent-precise figure in any core log record at INFO or above (synthetic data)."""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

import pytest

AMOUNTS = ("7777.77", "7,777.77", "31337.13", "31,337.13", "24560.64", "24,560.64", "23559.36", "23,559.36")
FY = 2025


@pytest.fixture
def p18_db(tmp_path, monkeypatch):
    from ledger_agent.core.database import AccountRepo, EntityRepo, TransactionRepo, init_db
    from ledger_agent.core.models import Account, AccountType, Entity, Transaction, TransactionType

    f = tmp_path / "p18.db"
    monkeypatch.setenv("FI_DB_PATH", str(f))
    monkeypatch.setenv("FI_WASH_SALE_CSV", str(tmp_path / "absent.csv"))
    import ledger_agent.core.accounting.wash_sale as wash_sale

    monkeypatch.setattr(wash_sale, "_DEFAULT_CSV", tmp_path / "absent-default.csv")
    init_db(f)
    EntityRepo.upsert(Entity(id="ent-p18", name="ENTITY_A", entity_type="LLC", state="MO"), f)
    AccountRepo.upsert(Account(
        id="acct-p18", entity_id="ent-p18", name="BANK_X", institution="BANK_X",
        account_type=AccountType.CHECKING, account_number_masked="acct_****1234"), f)
    rows = [("t1", date(FY, 3, 5), "7777.77", "4000", TransactionType.CREDIT),
            ("t2", date(FY, 4, 5), "-31337.13", "5021", TransactionType.DEBIT)]
    TransactionRepo.bulk_insert([Transaction(
        id=i, account_id="acct-p18", date=d, description="ITEM", amount=Decimal(a),
        transaction_type=t, statement_period=d.strftime("%Y-%m"), coa_code=c, coa_name="x")
        for i, d, a, c, t in rows], f)
    return f


def test_no_amounts_in_info_log_records(p18_db, caplog):
    from ledger_agent.core import api

    with caplog.at_level(logging.INFO):
        api.generate_form_1065(FY, allow_partial=True)
        for op in (lambda: api.generate_balance_sheet(FY), lambda: api.pte_estimate(FY),
                   lambda: api.audit_year(FY)):
            try:
                op()
            except Exception:  # noqa: BLE001 - only the log records matter here
                pass
    assert any(r.name.endswith("api") for r in caplog.records), "form 1065 must log something"
    for r in caplog.records:
        if r.levelno < logging.INFO:
            continue
        text = r.getMessage() + " " + str(r.__dict__)
        for amt in AMOUNTS:
            assert amt not in text, f"figure in log record from {r.name}"


def test_audit_mirror_carries_event_name_only(p18_db, caplog, monkeypatch):
    from ledger_agent.core import audit

    monkeypatch.setattr(audit, "_DISABLED", False)
    monkeypatch.setattr(audit, "_ensure_initialised", lambda: None)
    monkeypatch.setattr(audit, "_write_raw", lambda payload: None)

    with caplog.at_level(logging.INFO):
        audit.audit("report.generated", ordinary_income=Decimal("7777.77"))
    recs = [r for r in caplog.records if getattr(r, "audit_event", None)]
    assert recs and "7777.77" not in str(recs[0].__dict__)
