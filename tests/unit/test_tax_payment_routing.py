"""C-05 / D3: federal tax payment and state PTET routing (synthetic memos only)."""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from ledger_agent.core.accounting.withholding import classify_tax_payment
from ledger_agent.core.intelligence.rules.loader import route_tax_payment


@pytest.mark.parametrize("memo,code,tag", [
    ("ACH USATAXPYMT IRS 941 ENTITY_A", "5040", None),
    ("EFTPS FORM 940 DEPOSIT", "5040", None),
    ("IRS EFTPS 944 PAYMENT", "5040", None),
    ("ACH USATAXPYMT IRS 1040ES PARTNER_1", "3040", None),
    ("IRS EST TAX PARTNER_2", "3040", None),
    ("ESTIMATED TAX PAYMENT", "3040", None),
    ("ACH USATAXPYMT IRS ENTITY_A", "9999", "tax_payment_ambiguous"),
    ("EFTPS TAX PAYMENT", "9999", "tax_payment_ambiguous"),
    ("IRS 941 1040ES", "9999", "tax_payment_ambiguous"),
    ("ACH DEBIT MO-PTE DEPT OF REVENUE", "5045", "ptet_payment"),
    ("STATE DOR PTE PAYMENT", "5045", "ptet_payment"),
    ("PTET ESTIMATE", "5045", "ptet_payment"),
])
def test_routes(memo, code, tag):
    r = classify_tax_payment(memo)
    assert r is not None and r.code == code and r.tag == tag
    # The production router (classifier + local backend) must give the same route.
    assert route_tax_payment(memo) == r


@pytest.mark.parametrize("memo", ["FIRST AFFAIRS CHAIRS", "GitHub subscription", "AMAZON 94012"])
def test_non_tax_memos_not_routed(memo):
    assert classify_tax_payment(memo) is None
    assert route_tax_payment(memo) is None


def test_local_backend_routes_outflows_only():
    from ledger_agent.core.intelligence.ai_backend.local_backend import LocalBackend

    b = LocalBackend()
    assert b.classify_transaction("USATAXPYMT IRS 941", -10.0)["coa_code"] == "5040"
    assert b.classify_transaction("MO-PTE DEPT OF REV", -10.0)["coa_code"] == "5045"
    assert b.classify_transaction("USATAXPYMT IRS", -10.0)["coa_code"] == "9999"
    assert b.classify_transaction("IRS USATAXPYMT", -72.95)["coa_code"] == "9999"
    assert b.classify_transaction("IRS TREAS REFUND", 50.0)["coa_code"] == "3040"  # inflow


def test_5045_is_a_deduction_in_shared_pnl():
    from ledger_agent.core.accounting.pnl import compute_pnl

    t = SimpleNamespace(is_transfer=False, coa_code="5045", amount=Decimal("-100"))
    p = compute_pnl([t])
    assert p.deductions == Decimal("100") and p.equity_draws == Decimal("0")


def test_coa_has_5045_idempotent_and_migration(db):
    from ledger_agent.core.database import _COA_5045, get_conn, init_db

    init_db()
    init_db()
    with get_conn() as conn:
        rows = conn.execute("SELECT name, coa_type FROM coa WHERE code='5045'").fetchall()
        assert len(rows) == 1 and rows[0][1] == "expense"
        # v8 database lacking the row gets it from the v9 migration
        conn.execute("DELETE FROM coa WHERE code='5045'")
        conn.execute("UPDATE schema_meta SET value='8' WHERE key='version'")
    init_db()
    with get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM coa WHERE code='5045'").fetchone()[0] == 1
    assert _COA_5045[0] == "5045"


def test_withholding_skips_ptet_and_payroll_rows(db):
    from ledger_agent.core.accounting.withholding import find_misclassified_withholding
    from ledger_agent.core.database import get_conn, init_db

    init_db()
    with get_conn() as conn:
        conn.execute("INSERT INTO entities(id,name,entity_type,state,created_at) "
                     "VALUES('e1','E','LLC','MO','2024-01-01')")
        conn.execute("INSERT INTO accounts(id,entity_id,name,institution,account_type,"
                     "account_number_masked,created_at) VALUES('a1','e1','C','BANK_X',"
                     "'checking','acct_****1234','2024-01-01')")
        for i, (d, c) in enumerate([
            ("MO-PTE IRS ESTIMATED TAX", "5055"),      # PTET: stays an entity tax
            ("USATAXPYMT IRS 941", "5050"),             # payroll: not a draw
            ("IRS ESTIMATED TAX 1040ES", "5050"),       # partner estimate: reclassify
        ]):
            conn.execute(
                "INSERT INTO transactions(id,account_id,date,description,amount,"
                "transaction_type,coa_code,statement_period,is_transfer,created_at) "
                "VALUES(?,'a1','2024-03-01',?,'-10','debit',?,'2024-03',0,'2024-03-01')",
                (f"t{i}", d, c))
    assert find_misclassified_withholding("e1", 2024) == ["t2"]


def test_self_audit_counts_ambiguous():
    from ledger_agent.core.accounting.self_audit import check_tax_payment_ambiguous

    amb = SimpleNamespace(tags=["tax_payment_ambiguous"], amount=Decimal("-5"), account_id="a",
                          statement_period="2024-01", date="2024-01-02", coa_code="9999")
    ok = SimpleNamespace(tags=[], amount=Decimal("-5"), account_id="a",
                         statement_period="2024-01", date="2024-01-02", coa_code="5010")
    assert check_tax_payment_ambiguous([amb, ok]).status == "warn"
    assert len(check_tax_payment_ambiguous([amb, ok]).details) == 1
    assert check_tax_payment_ambiguous([ok]).status == "pass"
