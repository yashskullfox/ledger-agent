"""C-36: one statement that covers several months counts for all of them."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from ledger_agent.core import statement_period as sp
from ledger_agent.core.accounting.continuity import find_continuity
from ledger_agent.core.accounting.period_coverage import compute_period_coverage
from ledger_agent.core.database import AccountRepo, EntityRepo, SnapshotRepo, get_conn
from ledger_agent.core.exceptions import AggregationGap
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

FY = 2026


@pytest.mark.parametrize("text, period, first", [
    ("February 1, 2026 - March 31, 2026", "2026-03", "2026-02"),
    ("May 1, 2026 – June 30, 2026", "2026-06", "2026-05"),
    ("Apr 1 to Jun 30, 2026", "2026-06", "2026-04"),
    ("02/01/2026 through 03/31/2026", "2026-03", "2026-02"),
    ("2026-02-01 - 2026-03-31", "2026-03", "2026-02"),
    ("December 1, 2025 - January 31, 2026", "2026-01", "2025-12"),
    ("March 1, 2026 - March 31, 2026", "2026-03", "2026-03"),
    # a card cycle is one month
    ("January 15, 2026 - February 14, 2026", "2026-02", "2026-02"),
    # a year-to-date column beside the month, in either order
    ("March 1, 2026 - March 31, 2026 ... January 1, 2026 - March 31, 2026", "2026-03", "2026-03"),
    ("January 1, 2026 - March 31, 2026 ... March 1, 2026 - March 31, 2026", "2026-03", "2026-03"),
    # another period, a nonsense date, no range
    ("February 1, 2026 - March 31, 2026", "2026-04", "2026-04"),
    ("February 0, 2026 - March 31, 2026", "2026-03", "2026-03"),
    ("no dates here", "2026-03", "2026-03"),
])
def test_first_month(text, period, first):
    assert sp.first_month(text, period) == first


def test_months_between():
    assert sp.months_between("2025-12", "2026-02") == ["2025-12", "2026-01", "2026-02"]


def test_every_parser_gets_it_from_the_parsed_statement():
    def parsed(text):
        return ParsedStatement("p", StatementType.BROKERAGE, "Broker Y", "0000", "2026-03", "E",
                               snapshot=AccountSnapshot("", "2026-03", Decimal("1")),
                               raw_text=text).snapshot.period_start
    assert parsed("February 1, 2026 - March 31, 2026") == "2026-02"
    assert parsed("March 1, 2026 - March 31, 2026") is None


def _books(spans, *, other=range(1, 13), opening=None):
    """Account A holds (first, last) statements, account B one per month of *other*."""
    ent = Entity(name="ENTITY_A", entity_type="LLC", state="MO")
    EntityRepo.upsert(ent)
    ids = []
    for i, periods in enumerate((spans, [(m, m) for m in other])):
        acct = Account(entity_id=ent.id, name=f"acct{i}", institution=f"Bank X{i}",
                       account_type=AccountType.BROKERAGE, account_number_masked=f"000{i}")
        AccountRepo.upsert(acct)
        ids.append(acct.id)
        for first, last in periods:
            beg = (opening or {}).get((i, last), "100")
            SnapshotRepo.upsert(AccountSnapshot(
                acct.id, f"{FY}-{last:02d}", Decimal("100"), beginning_balance=Decimal(beg),
                period_start=f"{FY}-{first:02d}" if first != last else None))
    return ent.id, ids


_QUIET = [(1, 1), (2, 3), (4, 4), (5, 6), *((m, m) for m in range(7, 13))]


def test_combined_statements_complete_the_year(db):
    ent, _ = _books(_QUIET)
    cov = compute_period_coverage(ent, FY)
    assert not any(cov.missing.values()) and cov.basis == "full_year"
    with get_conn() as conn:
        res = find_continuity(conn, ent, FY)
    assert (res.gaps, res.breaks, res.checked) == ([], [], 20)


def test_a_really_missing_month_is_still_missing(db):
    ent, ids = _books([(1, 1), (3, 4), *((m, m) for m in range(5, 13))])
    cov = compute_period_coverage(ent, FY)
    assert cov.missing[ids[0]] == [2] and cov.complete_through_month == 1
    with get_conn() as conn:
        [gap] = find_continuity(conn, ent, FY).gaps
    assert (gap["from_period"], gap["to_period"]) == ("2026-01", "2026-03")


def test_an_opening_that_does_not_follow_makes_all_its_months_incomplete(db):
    ent, ids = _books(_QUIET, opening={(0, 3): "90"})
    cov = compute_period_coverage(ent, FY)
    assert cov.unreconciled[ids[0]] == [2, 3] and cov.complete_through_month == 1


def test_figures_never_stop_inside_a_combined_statement(db):
    # B ends in February, so A's February-March statement cannot be used in part.
    ent, _ = _books([(1, 1), (2, 3)], other=(1, 2))
    assert compute_period_coverage(ent, FY).complete_through_month == 1


def test_a_statement_across_a_quarter_end_gives_no_quarter_figure(db):
    ent, _ = _books([(1, 1), (2, 2), (3, 4)], other=range(1, 5))
    cov = compute_period_coverage(ent, FY)
    assert (cov.basis, cov.through_period) == ("partial_quarter", "2026-04")


def test_balance_sheet_inside_a_combined_statement_says_why(db):
    from ledger_agent.core import api
    from ledger_agent.core.database import TransactionRepo
    _, ids = _books(_QUIET)
    TransactionRepo.bulk_insert([Transaction(
        account_id=ids[1], date=date(FY, 2, 3), description="x", raw_description="x",
        amount=Decimal("1"), transaction_type=TransactionType.CREDIT,
        statement_period=f"{FY}-02", coa_code="4020", coa_name="Service Revenue")])
    with pytest.raises(AggregationGap, match="together with 2026-03"):
        api.generate_balance_sheet(FY, period=f"{FY}-02")


def test_scanning_again_updates_only_the_covered_months(db):
    _, ids = _books([(m, m) for m in (1, 3)], other=())
    stored = SnapshotRepo.get(ids[0], "2026-03")
    again = AccountSnapshot("", "2026-03", Decimal("999"), period_start="2026-02")
    assert SnapshotRepo.refresh_period_start(ids[0], again)
    assert not SnapshotRepo.refresh_period_start(ids[0], again)
    now = SnapshotRepo.get(ids[0], "2026-03")
    assert now.period_start == "2026-02" and now.ending_balance == stored.ending_balance


def test_schema_9_database_gains_the_column(tmp_path):
    from ledger_agent.core.database import init_db
    path = tmp_path / "old.db"
    init_db(path)
    with get_conn(path) as conn:
        conn.execute("ALTER TABLE account_snapshots DROP COLUMN period_start")
        conn.execute("UPDATE schema_meta SET value='9' WHERE key='version'")
    init_db(path)
    init_db(path)
    with get_conn(path) as conn:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(account_snapshots)")]
        version = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0]
    assert cols.count("period_start") == 1 and version == "10"
