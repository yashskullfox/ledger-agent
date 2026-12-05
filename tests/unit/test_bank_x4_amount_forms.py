"""R-13: BANK_X4 transaction lines in every amount form. Synthetic lines only."""
from __future__ import annotations

from decimal import Decimal

import pytest

import ledger_agent.core.parsers  # noqa: F401
from ledger_agent.core.parsers.registry import ParserRegistry

P = ParserRegistry.get("bank_x4_checking")()


def _rows(lines, is_debit=True):
    sec = (["Other Withdrawals"] + lines + ["Total Other Withdrawals 99.00"]) if is_debit else (
        ["Other Deposits"] + lines + ["Total Other Deposits 99.00"])
    return P._parse_section(sec, 2026, "2026-06", is_debit=is_debit)


@pytest.mark.parametrize("line", [
    "Jun05Debit Card Purchases$12.34-",  # redaction: allow
    "Jun05SAMPLE ITEM-$12.34",  # redaction: allow
    "Jun05SAMPLE ITEM ($12.34)",  # redaction: allow
    "Jun05SAMPLE ITEM $ 12.34-",
    "Jun05SAMPLE ITEM 12.34-",
    "Jun05SAMPLE ITEM 12.34",
    "Jun05SAMPLE ITEM -12.34",
    "Jun05SAMPLE ITEM$12.34",  # redaction: allow
    "Jun05 SAMPLE # REF-7 ITEM 1,012.34-".replace("1,012.34", "12.34"),
])
def test_amount_forms_debit(line):
    rows = _rows([line])
    assert len(rows) == 1 and rows[0].amount == Decimal("-12.34")


def test_amount_forms_deposit_and_thousands():
    rows = _rows(["Jun05SAMPLE ITEM 1,012.34"], is_debit=False)
    assert len(rows) == 1 and rows[0].amount == Decimal("1012.34")


@pytest.mark.parametrize("line", [
    "SAMPLE ITEM 12.34-",                 # no date
    "Total Other Withdrawals 12.34",      # total line (also ends the section)
    "Jun05SAMPLE ITEM",                   # no amount
    "Jun05SAMPLE ITEM 12.3",              # malformed amount
])
def test_negative_cases(line):
    assert _rows([line]) == []
