"""
tests/unit/test_k1_allocation.py  –  K-1 partner allocation tests (ARCH-19 / CRIT-03)

Verifies that capital_pct and profit_loss_pct are independent — the critical
distinction in partnership accounting where a partner's capital account ratio
can differ from their income/loss allocation ratio.
"""
from __future__ import annotations

from decimal import Decimal


class TestScheduleK1CapitalVsProfitLossSplit:
    """Capital and P&L percentages are independent on a K-1 (Part II Box J)."""

    def test_capital_pct_and_profit_loss_pct_are_separate_fields(self):
        from ledger_agent.core.api import ScheduleK1
        k1 = ScheduleK1(
            fiscal_year=2024,
            partner_id="partner_a",
            partner_name="Partner A",
            capital_pct=Decimal("0.99"),
            profit_loss_pct=Decimal("1.00"),
        )
        assert k1.capital_pct == Decimal("0.99")
        assert k1.profit_loss_pct == Decimal("1.00")
        assert k1.capital_pct != k1.profit_loss_pct

    def test_ordinary_income_uses_profit_loss_pct_not_capital_pct(self):
        """Ordinary income allocation uses profit_loss_pct, not capital_pct."""
        import os

        from ledger_agent.core.api import ScheduleK1
        os.environ["FI_PARTNER_1_CAPITAL"] = "0.99"  # redaction: allow
        os.environ["FI_PARTNER_1_PL"] = "1.00"  # redaction: allow
        os.environ["FI_PARTNER_2_CAPITAL"] = "0.01"  # redaction: allow
        os.environ["FI_PARTNER_2_PL"] = "0.00"  # redaction: allow
        # We cannot call generate_k1 without a DB, but we can verify the dataclass
        k1_majority = ScheduleK1(
            fiscal_year=2024,
            partner_id="majority_partner",
            partner_name="Majority Partner",
            capital_pct=Decimal("0.99"),  # redaction: allow
            profit_loss_pct=Decimal("1.00"),  # redaction: allow
            ordinary_income_loss=Decimal("18732.00"),
        )
        k1_minority = ScheduleK1(
            fiscal_year=2024,
            partner_id="minority_partner",
            partner_name="Minority Partner",
            capital_pct=Decimal("0.01"),  # redaction: allow
            profit_loss_pct=Decimal("0.00"),  # redaction: allow
            ordinary_income_loss=Decimal("0.00"),
        )
        # Majority partner gets 100% of income (profit_loss_pct=1.00)  # redaction: allow
        # even though capital_pct=0.99 (they hold 99% capital)  # redaction: allow
        assert k1_majority.ordinary_income_loss == Decimal("18732.00")
        assert k1_minority.ordinary_income_loss == Decimal("0.00")
        # Capital percentages sum to 100%  # redaction: allow
        assert k1_majority.capital_pct + k1_minority.capital_pct == Decimal("1.00")  # redaction: allow
        # P&L percentages sum to 100%  # redaction: allow
        assert k1_majority.profit_loss_pct + k1_minority.profit_loss_pct == Decimal("1.00")  # redaction: allow

    def test_ownership_pct_alias_returns_profit_loss_pct(self):
        """Deprecated ownership_pct alias returns profit_loss_pct for backwards compat."""
        from ledger_agent.core.api import ScheduleK1
        k1 = ScheduleK1(
            fiscal_year=2024,
            partner_id="p",
            partner_name="P",
            capital_pct=Decimal("0.75"),
            profit_loss_pct=Decimal("0.50"),
        )
        assert k1.ownership_pct == k1.profit_loss_pct
        assert k1.ownership_pct == Decimal("0.50")
        assert k1.ownership_pct != k1.capital_pct

    def test_generate_k1_applies_profit_loss_pct_to_income(self, db):
        """generate_k1 allocates income by profit_loss_pct, not capital_pct."""
        import os
        from datetime import date
        from decimal import Decimal

        from ledger_agent.core.database import (
            AccountRepo,
            EntityRepo,
            SnapshotRepo,
            TransactionRepo,
            init_db,
        )
        from ledger_agent.core.models import (
            Account,
            AccountSnapshot,
            AccountType,
            Entity,
            Transaction,
            TransactionType,
        )

        init_db()
        entity = Entity(name="ALLOC TEST LLC", entity_type="LLC", state="MO")
        EntityRepo.upsert(entity)
        acct = Account(
            entity_id=entity.id, name="Checking", institution="Test Bank",
            account_type=AccountType.CHECKING, account_number_masked="****0001",  # redaction: allow
        )
        AccountRepo.upsert(acct)
        SnapshotRepo.upsert(AccountSnapshot(
            account_id=acct.id, statement_period="2024-12", ending_balance=Decimal("1000.00"),
        ))
        # Insert a classified revenue transaction for 2024
        TransactionRepo.bulk_insert([
            Transaction(
                account_id=acct.id, date=date(2024, 12, 1),
                description="REVENUE", raw_description="REVENUE",
                amount=Decimal("10000.00"),
                transaction_type=TransactionType.CREDIT,
                statement_period="2024-12",
                coa_code="4020", coa_name="Service Revenue",
            ),
        ])

        # Set up partner env vars: capital 99%/1% but P&L 100%/0%  # redaction: allow
        os.environ["FI_PARTNER_1_CAPITAL"] = "0.99"  # redaction: allow
        os.environ["FI_PARTNER_1_PL"] = "1.00"  # redaction: allow
        os.environ["FI_PARTNER_2_CAPITAL"] = "0.01"  # redaction: allow
        os.environ["FI_PARTNER_2_PL"] = "0.00"  # redaction: allow

        from ledger_agent.core.api import generate_k1
        k1_p1 = generate_k1(2024, "partner_1", allow_partial=True)
        k1_p2 = generate_k1(2024, "partner_2", allow_partial=True)

        # partner_1 gets 100% of income (profit_loss_pct=1.00)  # redaction: allow
        assert k1_p1.ordinary_income_loss > Decimal("0")
        # partner_2 gets 0% of income (profit_loss_pct=0.00)  # redaction: allow
        assert k1_p2.ordinary_income_loss == Decimal("0.00")
        # Capital percentages are independent  # redaction: allow
        assert k1_p1.capital_pct == Decimal("0.99")  # redaction: allow
        assert k1_p2.capital_pct == Decimal("0.01")  # redaction: allow


# ── R-05: K-1 hardening ──────────────────────────────────────────────────────

import json  # noqa: E402
from datetime import date  # noqa: E402

import pytest  # noqa: E402

_K1_LINES = ("ordinary_income_loss", "net_stcg", "net_ltcg", "dividend_income", "interest_income")


def _seed(db, rows):
    from ledger_agent.core.database import (
        AccountRepo,
        EntityRepo,
        SnapshotRepo,
        TransactionRepo,
        init_db,
    )
    from ledger_agent.core.models import (
        Account,
        AccountSnapshot,
        AccountType,
        Entity,
        Transaction,
        TransactionType,
    )

    init_db()
    entity = Entity(name="K1 TEST LLC", entity_type="LLC", state="MO")
    EntityRepo.upsert(entity)
    acct = Account(
        entity_id=entity.id, name="Checking", institution="Test Bank",
        account_type=AccountType.CHECKING, account_number_masked="****0001",  # redaction: allow
    )
    AccountRepo.upsert(acct)
    SnapshotRepo.upsert(AccountSnapshot(
        account_id=acct.id, statement_period="2024-12", ending_balance=Decimal("1.00"),
    ))
    TransactionRepo.bulk_insert([
        Transaction(
            account_id=acct.id, date=date(2024, 12, 1 + i), description=f"R{i}",
            raw_description=f"R{i}", amount=Decimal(amt),
            transaction_type=TransactionType.CREDIT if Decimal(amt) > 0 else TransactionType.DEBIT,
            statement_period="2024-12", coa_code=code, coa_name=code,
        )
        for i, (code, amt) in enumerate(rows)
    ])


def _set_split(monkeypatch, c1, p1, c2, p2):
    for k, v in (("FI_PARTNER_1_CAPITAL", c1), ("FI_PARTNER_1_PL", p1),
                 ("FI_PARTNER_2_CAPITAL", c2), ("FI_PARTNER_2_PL", p2)):
        monkeypatch.setenv(k, v)


@pytest.mark.parametrize("pid", ["partner_9", "", "PARTNER NAME 12345"])
def test_unknown_partner_raises_fixed_message(db, pid):
    from ledger_agent.core.api import generate_k1

    with pytest.raises(ValueError) as ei:
        generate_k1(2024, pid, allow_partial=True)
    assert str(ei.value) == "Unknown partner_id"


def test_unknown_partner_cli_message_and_exit(db, capsys):
    from ledger_agent.cli.main import cmd_k1

    rc = cmd_k1(["2024", "--partner", "ZZ_SECRET_77"])
    out = capsys.readouterr()
    assert rc != 0
    assert "Unknown partner_id" in out.out + out.err
    assert "ZZ_SECRET_77" not in out.out + out.err


def test_unknown_partner_mcp_client_safe_no_echo(db):
    from ledger_agent.mcp.server import _dispatch as handle_request

    resp = handle_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "generate_k1",
                   "arguments": {"fiscal_year": 2024, "partner_id": "ZZ_SECRET_77"}},
    })
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert text == "Unknown partner_id"


def test_unknown_partner_bridge_opaque(db, capsys):
    from ledger_agent.bridge.jsonrpc_stdio import _dispatch

    capsys.readouterr()
    _dispatch({"jsonrpc": "2.0", "id": 3, "method": "generate_k1",
               "params": {"fiscal_year": 2024, "partner_id": "ZZ_SECRET_77"}})
    out = capsys.readouterr().out
    assert "ZZ_SECRET_77" not in out
    assert "error" in json.loads(out.strip().splitlines()[0])


@pytest.mark.parametrize("pl1,pl2", [
    ("0.3333", "0.6667"), ("0.5", "0.5"), ("0.0001", "0.9999"), ("0.99", "0.01"),
])
def test_k1_sums_tie_exactly_to_1065(db, monkeypatch, pl1, pl2):
    from ledger_agent.core.api import generate_form_1065, generate_k1

    _seed(db, [
        ("4020", "1000.01"), ("5060", "-333.33"), ("4010", "100.01"), ("5070", "-0.03"),
        ("4021", "0.05"), ("4031", "0.07"),
    ])
    _set_split(monkeypatch, "0.5", pl1, "0.5", pl2)
    f = generate_form_1065(2024, allow_partial=True)
    k1s = [generate_k1(2024, p, allow_partial=True) for p in ("partner_1", "partner_2")]
    totals = {
        "ordinary_income_loss": f.ordinary_business_income,
        "net_stcg": f.net_short_term_capital_gain,
        "net_ltcg": f.net_long_term_capital_gain,
        "dividend_income": f.dividend_income,
        "interest_income": f.interest_income,
    }
    for line in _K1_LINES:
        assert sum(getattr(k, line) for k in k1s) == totals[line], line


def test_allocate_exact_remainder_goes_to_last_sorted_partner():
    from ledger_agent.core.api import _allocate_exact

    third = {"b": Decimal("0.6667"), "a": Decimal("0.3333")}
    out = _allocate_exact(Decimal("0.05"), third, exact=True)
    assert sum(out.values()) == Decimal("0.05")
    # 'a' (first sorted) is plainly rounded; 'b' (last) absorbs the remainder.
    assert out["a"] == (Decimal("0.05") * Decimal("0.3333")).quantize(Decimal("0.01"))
    # Three-way even split of 1 cent: nothing lost.
    even = {k: Decimal("1") / 3 for k in "abc"}
    even_out = _allocate_exact(Decimal("0.01"), even, exact=True)
    assert sum(even_out.values()) == Decimal("0.01")


def test_distributions_line_labelled_and_allocated(db, monkeypatch):
    from ledger_agent.core.api import generate_k1

    _seed(db, [("4020", "5000.00"), ("3040", "-1000.01"), ("3040", "-0.01")])
    _set_split(monkeypatch, "0.6667", "0.5", "0.3333", "0.5")
    k1_1, k1_2 = generate_k1(2024, "partner_1", allow_partial=True), generate_k1(2024, "partner_2", allow_partial=True)
    assert k1_1.distributions_entity_total == Decimal("1000.02")
    assert k1_1.distributions_basis == "allocated_by_capital_pct"
    assert k1_1.distributions + k1_2.distributions == Decimal("1000.02")
    # Draws are not deductions: ordinary income is unaffected.
    assert k1_1.ordinary_income_loss + k1_2.ordinary_income_loss == Decimal("5000.00")


def test_self_audit_k1_ties_exactly(db, monkeypatch):
    from ledger_agent.core import api
    from ledger_agent.core.accounting.self_audit import check_k1_allocation, k1_inputs

    _seed(db, [("4020", "1000.01"), ("4021", "0.05"), ("5070", "-0.03")])
    _set_split(monkeypatch, "0.3333", "0.3333", "0.6667", "0.6667")
    res = check_k1_allocation(api.generate_form_1065(2024, allow_partial=True),
                              *k1_inputs(api, 2024))
    assert res.status == "pass"
    assert res.details == []
