"""
tests/unit/test_continuity.py  –  Per-account continuity, report only (R-02 / D4)
"""
from __future__ import annotations

from decimal import Decimal

import pytest

FY = 2025


@pytest.fixture
def acct(db):
    from ledger_agent.core.database import AccountRepo, EntityRepo, init_db
    from ledger_agent.core.models import Account, AccountType, Entity

    init_db()
    entity = Entity(name="CONT TEST LLC", entity_type="LLC", state="MO")
    EntityRepo.upsert(entity)
    a = Account(
        entity_id=entity.id, name="Checking", institution="Test Bank",
        account_type=AccountType.CHECKING, account_number_masked="****9999",  # redaction: allow
    )
    AccountRepo.upsert(a)
    return entity, a


def _snap(account_id, period, end, beg=None):
    from ledger_agent.core.database import SnapshotRepo
    from ledger_agent.core.models import AccountSnapshot

    SnapshotRepo.upsert(AccountSnapshot(
        account_id=account_id, statement_period=period, ending_balance=Decimal(str(end)),
        beginning_balance=None if beg is None else Decimal(str(beg)),
    ))


def _txn_count():
    from ledger_agent.core.database import get_conn

    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]


def test_normal_activity_is_not_a_discontinuity(acct):
    from ledger_agent.core.accounting.continuity import list_discontinuities

    entity, a = acct
    _snap(a.id, f"{FY}-01", "1000.00", beg="900.00")
    _snap(a.id, f"{FY}-02", "5500.00", beg="1000.00")  # big movement, openings tie
    assert list_discontinuities(entity.id, FY) == []


def test_opening_not_equal_prior_closing_is_a_break(acct):
    from ledger_agent.core.accounting.continuity import list_discontinuities

    entity, a = acct
    _snap(a.id, f"{FY}-01", "1000.00", beg="900.00")
    _snap(a.id, f"{FY}-02", "1200.00", beg="1050.00")
    assert list_discontinuities(entity.id, FY) == [{
        "account_id": a.id, "account_type": "checking", "period": f"{FY}-02",
        "opening_minus_prior_closing": "50.00",
    }]


def test_prior_year_december_seeds_january(acct):
    from ledger_agent.core.accounting.continuity import find_continuity
    from ledger_agent.core.database import get_conn

    entity, a = acct
    _snap(a.id, f"{FY - 1}-12", "100.00")
    _snap(a.id, f"{FY}-01", "120.00", beg="90.00")
    with get_conn() as conn:
        res = find_continuity(conn, entity.id, FY)
    assert res.checked == 1
    assert res.breaks[0]["period"] == f"{FY}-01"
    assert res.breaks[0]["opening_minus_prior_closing"] == "-10.00"


def test_missing_month_is_a_gap_not_a_break(acct):
    from ledger_agent.core.accounting.continuity import find_continuity
    from ledger_agent.core.database import get_conn

    entity, a = acct
    _snap(a.id, f"{FY}-01", "100.00", beg="50.00")
    _snap(a.id, f"{FY}-03", "300.00", beg="999.00")
    with get_conn() as conn:
        res = find_continuity(conn, entity.id, FY)
    assert res.breaks == [] and len(res.gaps) == 1


def test_no_data_returns_empty(db):
    from ledger_agent.core.accounting.continuity import list_discontinuities
    from ledger_agent.core.database import init_db

    init_db()
    assert list_discontinuities("nonexistent-entity", FY) == []


def test_break_creates_no_transaction_row(acct):
    from ledger_agent.core.accounting.continuity import list_discontinuities

    entity, a = acct
    _snap(a.id, f"{FY}-01", "1000.00", beg="900.00")
    _snap(a.id, f"{FY}-02", "1200.00", beg="1050.00")
    before = _txn_count()
    assert list_discontinuities(entity.id, FY)
    assert _txn_count() == before


def test_materialise_function_is_gone():
    from ledger_agent.core.accounting import continuity

    assert not hasattr(continuity, "materialise_prior_period_adjustments")
