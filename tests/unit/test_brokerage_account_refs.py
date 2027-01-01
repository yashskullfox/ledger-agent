"""C-29: brokerage account numbers (shape 99-999999-9) in the firewall and owner rule.

All numbers are synthetic and built at run time.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from ledger_agent.core.intelligence import owner_draws as od
from ledger_agent.core.models import Transaction, TransactionType
from ledger_agent.core.privacy import (
    PrivacyLeakError,
    audit_egress,
    contains_account_reference,
    redact,
)

MID = "0" * 5 + "1"
BASE = f"00-{MID}"
FULL = f"{BASE}-7"
LAST4 = "0017"
SCOPES = ("openai", "gemini", "anthropic", "openai_compatible", "ollama",
          "ai_classification", "ai_context", "mcp_response", "memory_file")


def _txn(text: str, amount: str) -> Transaction:
    out = amount.startswith("-")
    return Transaction(
        account_id="", date=date(2026, 1, 5), description=text, raw_description=text,
        amount=Decimal(amount), statement_period="2026-01", is_transfer=True,
        transaction_type=TransactionType.TRANSFER_OUT if out else TransactionType.TRANSFER_IN,
        coa_code="9000", coa_name="Inter-Account Transfer",
    )


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("number", [FULL, BASE, f"Z{BASE}", f"Z{FULL}"])
def test_firewall_masks_brokerage_number(scope, number):
    out, _ = redact(f"TRANSFERRED FROM VS {number} CASH", scope=scope)
    assert MID not in out
    assert not any(c.isdigit() for c in out.split("<")[0])


def test_egress_audit_blocks_brokerage_number():
    text = f"TRANSFERRED TO {FULL}"
    assert contains_account_reference(text) == "account_reference"
    with pytest.raises(PrivacyLeakError):
        audit_egress({"content": text})


@pytest.mark.parametrize("text", ["2026-01-15", "01-15-2026", "CHECK 1234", "10-20 UNITS"])
def test_dates_and_short_numbers_are_not_accounts(text):
    assert contains_account_reference(text) is None
    assert od.account_refs(text) == []


def test_refs_use_last4_of_the_whole_number():
    assert od.account_refs(f"TRANSFERRED FROM {FULL}") == [LAST4]


def test_listed_brokerage_account_draw_and_contribution(monkeypatch):
    monkeypatch.setattr(od, "OWNER_DRAW_LAST4", frozenset({LAST4}))
    monkeypatch.setattr(od, "PARTNER_BY_LAST4", {LAST4: "partner_1"})
    out, inc = _txn(f"TRANSFERRED TO {FULL}", "-100"), _txn(f"TRANSFERRED FROM {FULL}", "100")
    assert od.apply_owner_draw_rule(out, own_last4=set()) == "draw"
    assert od.apply_owner_draw_rule(inc, own_last4=set()) == "contribution"
    assert (out.coa_code, inc.coa_code) == ("3040", "3010")
    assert not out.is_transfer and not inc.is_transfer
    assert od.partner_tag(out) == od.partner_tag(inc) == "partner_1"


def test_unlisted_is_candidate_and_own_account_is_not(monkeypatch):
    monkeypatch.setattr(od, "OWNER_DRAW_LAST4", frozenset())
    assert od.apply_owner_draw_rule(_txn(f"TO {FULL}", "-9"), own_last4=set()) == "candidate"
    for own in (LAST4, "0001"):  # with / without the suffix
        assert od.apply_owner_draw_rule(_txn(f"TO {FULL}", "-9"), own_last4={own}) is None
