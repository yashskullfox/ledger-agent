"""Q-03: entity-level PTET statement rows (5045 + ptet_payment) feed pte_payments."""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

import pytest

ENTITY_ID = "ent-q03"
ACCT_ID = "acct-q03"


@pytest.fixture
def q03_db(tmp_path, monkeypatch):
    from ledger_agent.core.database import AccountRepo, EntityRepo, init_db
    from ledger_agent.core.models import Account, AccountType, Entity

    f = tmp_path / "q03.db"
    monkeypatch.setenv("FI_DB_PATH", str(f))
    init_db(f)
    EntityRepo.upsert(Entity(id=ENTITY_ID, name="ENTITY_A", entity_type="LLC", state="MO"), f)
    AccountRepo.upsert(
        Account(id=ACCT_ID, entity_id=ENTITY_ID, name="BANK_X", institution="BANK_X",
                account_type=AccountType.CHECKING, account_number_masked="acct_****1234"), f)
    return f


def _txn(tid, d, amount, code, tags):
    from ledger_agent.core.database import TransactionRepo
    from ledger_agent.core.models import Transaction, TransactionType

    TransactionRepo.bulk_insert([Transaction(
        id=tid, account_id=ACCT_ID, date=d, description="PAYMENT", amount=Decimal(amount),
        transaction_type=TransactionType.DEBIT, statement_period=d.strftime("%Y-%m"),
        coa_code=code, coa_name="x", tags=tags)])


def _rows():
    from ledger_agent.core.database import PTEPaymentRepo
    return PTEPaymentRepo.list_for_year(ENTITY_ID, 2025)


def test_ptet_row_creates_payment_in_quarter_and_is_idempotent(q03_db):
    from ledger_agent.core import api

    _txn("t1", date(2025, 6, 10), "-100.00", "5045", ["ptet_payment"])
    assert api.link_statement_pte_payments(ENTITY_ID) == 1
    assert api.link_statement_pte_payments(ENTITY_ID) == 0
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["quarter"] == "Q2" and rows[0]["amount"] == "100.00"
    assert rows[0]["source"] == "statement:t1"


def test_quarter_boundaries():
    from ledger_agent.core.api import _pte_quarter_for as q

    assert q(date(2026, 1, 10)) == (2025, "Q4")
    assert q(date(2025, 4, 15)) == (2025, "Q1")
    assert q(date(2025, 9, 16)) == (2025, "Q4")


def test_partner_and_ambiguous_rows_create_none(q03_db):
    from ledger_agent.core import api

    _txn("t2", date(2025, 6, 10), "-50.00", "3040", ["partner_tax"])
    _txn("t3", date(2025, 6, 11), "-50.00", "9999", ["tax_payment_ambiguous"])
    assert api.link_statement_pte_payments(ENTITY_ID) == 0
    assert _rows() == []


def test_manual_entry_wins_and_warns(q03_db, caplog):
    from ledger_agent.core import api

    api.record_pte_payment(2025, "Q2", Decimal("80.00"))
    _txn("t4", date(2025, 6, 10), "-100.00", "5045", ["ptet_payment"])
    with caplog.at_level(logging.WARNING):
        assert api.link_statement_pte_payments(ENTITY_ID) == 0
    assert [r["source"] for r in _rows()] == ["manual"]
    assert any("manual entry exists" in m for m in caplog.messages)
    assert "100" not in " ".join(caplog.messages)


def test_pte_estimate_paid_ytd_includes_statement_payment(q03_db):
    from ledger_agent.core import api

    _txn("t5", date(2025, 3, 10), "-123.00", "5045", ["ptet_payment"])
    api.link_statement_pte_payments(ENTITY_ID)
    est = api.pte_estimate(2025)
    assert Decimal(str(est.paid_ytd)) == Decimal("123.00")


def test_manual_recorded_after_statement_link_is_not_double_counted(q03_db):
    """Reviewer (Q-03): manual wins at read time too, whichever row came first."""
    from ledger_agent.core import api

    _txn("t6", date(2025, 6, 10), "-100.00", "5045", ["ptet_payment"])
    assert api.link_statement_pte_payments(ENTITY_ID) == 1
    api.record_pte_payment(2025, "Q2", Decimal("80.00"))
    est = api.pte_estimate(2025)
    assert Decimal(str(est.paid_ytd)) == Decimal("80.00")

