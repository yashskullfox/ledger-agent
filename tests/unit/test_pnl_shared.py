"""R-06: one shared P&L feeds the balance sheet and the 1065 (synthetic data only)."""
from __future__ import annotations

import sqlite3
from decimal import Decimal
from types import SimpleNamespace

import pytest

D = Decimal


def _seed(db_path):
    from ledger_agent.core.database import init_db

    init_db(db_path)
    con = sqlite3.connect(str(db_path))
    con.execute("INSERT INTO entities(id,name,entity_type,state,created_at) VALUES(?,?,?,?,?)",
                ("e1", "ENTITY_A", "LLC", "MO", "2024-01-01"))
    con.execute(
        "INSERT INTO accounts(id,entity_id,name,institution,account_type,"
        "account_number_masked,created_at) VALUES(?,?,?,?,?,?,?)",
        ("a1", "e1", "BANK_X Checking", "BANK_X", "checking", "acct_****1234", "2024-01-01"),
    )
    rows = [
        ("t1", "2024-06-01", "1000.00", "4020", 0),    # revenue
        ("t2", "2024-06-02", "-200.00", "5010", 0),    # expense
        ("t3", "2024-06-03", "30.00", "5010", 0),      # refund on expense code
        ("t4", "2024-06-04", "-300.00", "5061", 0),    # COGS
        ("t5", "2024-06-05", "-100.00", "5030", 0),    # margin interest
        ("t6", "2024-06-06", "50.00", "4031", 0),      # interest income
        ("t7", "2024-06-07", "400.00", "4011", 0),     # LTCG
        ("t8", "2024-06-08", "-50.00", "5075", 0),     # LT loss
        ("t9", "2024-06-09", "-999.00", "5010", 1),    # transfer (ignored)
        ("t10", "2024-06-10", "-80.00", "5050", 0),    # equity draw (5050)
        ("t11", "2024-06-11", "-70.00", "3040", 0),    # owner draw (not P&L)
    ]
    con.executemany(
        "INSERT INTO transactions(id,account_id,date,description,amount,transaction_type,"
        "coa_code,statement_period,is_transfer,created_at) "
        "VALUES(?,?,?,?,?,'debit',?,'2024-06',?,?)",
        [(i, "a1", d, "d", a, c, t, d) for i, d, a, c, t in rows],
    )
    con.commit()
    con.close()


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    monkeypatch.setenv("FI_DB_PATH", str(tmp_path / "t.db"))
    _seed(tmp_path / "t.db")


def test_refund_nets_in_both(seeded):
    import ledger_agent.core.api as api
    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder

    f = api.generate_form_1065(2024, allow_partial=True)
    assert f.total_deductions == D("170.00")  # 200 expense - 30 refund
    bs = BalanceSheetBuilder("e1", "2024-06", pl_periods=["2024-06"]).build()
    line = next(x for x in bs.lines if x.coa_code == "5010")
    assert line.amount == D("-170.00")


def test_bs_ni_and_book_income_agree(seeded):
    import ledger_agent.core.api as api
    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder
    from ledger_agent.core.accounting.self_audit import check_income_consistency

    f = api.generate_form_1065(2024, allow_partial=True)
    bs = BalanceSheetBuilder("e1", "2024-06", pl_periods=["2024-06"]).build()
    book = (f.ordinary_business_income + f.net_short_term_capital_gain
            + f.net_long_term_capital_gain + f.dividend_income + f.interest_income
            - f.investment_interest_expense)
    # 1000 - 300 - 170 + 350 + 50 - 100 = 830 ; BS also books the 5050 draw (-80)
    assert book == D("830.00")
    assert bs.net_income == D("750.00") == book - bs.pnl.equity_draws
    assert bs.pnl.book_income == book
    assert check_income_consistency(bs, f).status == "pass"


def test_wash_sale_is_tax_only(seeded):
    from types import SimpleNamespace

    from ledger_agent.core.accounting.self_audit import check_income_consistency

    f = SimpleNamespace(
        ordinary_business_income=D("0"), net_short_term_capital_gain=D("40"),
        net_long_term_capital_gain=D("0"), dividend_income=D("0"),
        interest_income=D("0"), investment_interest_expense=D("0"),
    )
    bs = SimpleNamespace(net_income=D("0"), pnl=None)
    assert check_income_consistency(bs, f).status == "warn"
    assert check_income_consistency(bs, f, wash_sale_disallowed=D("40")).status == "pass"


def test_reversal_on_revenue_nets():
    from ledger_agent.core.accounting.pnl import compute_pnl

    t = lambda c, a, tr=False: SimpleNamespace(coa_code=c, amount=D(a), is_transfer=tr)  # noqa: E731
    p = compute_pnl([t("4020", "100"), t("4020", "-25"), t("5010", "-10"), t("4020", "9", True)])
    assert p.revenue == D("75") and p.deductions == D("10") and p.net_income == D("65")
