"""D14 (C-23): a payroll provider's tax debit is a payroll-tax deposit (5040)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from ledger_agent.core.intelligence import classifier as cl
from ledger_agent.core.models import Transaction, TransactionType


class _Memory:
    """Stands in for fuzzy memory: replays wages for anything it is asked about."""

    def __init__(self):
        self.remembered: list[str] = []

    def lookup(self, *_a, **_k):
        return ("5021", "Payroll & Wages", False, 100.0)

    def remember(self, description, *_a, **_k):
        self.remembered.append(description)


@pytest.fixture()
def memory(monkeypatch):
    mem = _Memory()
    monkeypatch.setattr(cl, "get_memory", lambda: mem)
    return mem


def _code(description: str, amount: str = "-100") -> str:
    txn = Transaction(
        id="t1", account_id="a1", date=date(2026, 1, 15), description=description,
        amount=Decimal(amount), transaction_type=TransactionType.DEBIT,
        statement_period="2026-01",
    )
    return cl.classify_transaction(txn, []).coa_code


@pytest.mark.parametrize("description", [
    "INTUIT 12345 TAX ACH",
    "QUICKBOOKS TAX",
    "INTUIT STATE TAX",
    "INTUIT IMPUESTOS 123",
])
def test_provider_tax_debit_is_payroll_tax_and_not_remembered(memory, description):
    assert _code(description) == "5040"
    assert memory.remembered == []


@pytest.mark.parametrize("description, expected", [
    ("INTUIT PAYROLL ACH", "5021"),            # net pay
    ("GUSTO NET 123", "5021"),
    ("IRS 1040-ES TAX", "3040"),               # partners' estimates
    ("INTUIT 1040-ES TAX", "3040"),
    ("USATAXPYMT IRS", "9999"),                # D9: bare federal marker
    ("INTUIT USATAXPYMT TAX", "9999"),
    ("INTUIT PTET TAX", "5045"),
])
def test_other_tax_and_pay_routes_unchanged(memory, description, expected):
    assert _code(description) == expected


@pytest.mark.parametrize("description, amount", [
    ("INTUIT TURBOTAX", "-100"),
    ("INTUIT TURBO TAX", "-100"),
    ("INTUIT TAX REFUND", "100"),   # inflow
    ("INTUITIVE TAX", "-100"),      # provider names are whole words
])
def test_not_a_provider_tax_debit(memory, description, amount):
    assert _code(description, amount) != "5040"


def test_version_stamp():
    assert cl.CLASSIFIER_VERSION == "1.4"
