"""R-13: BANK_X4 transaction lines in every amount form. Synthetic lines only."""
from __future__ import annotations

from decimal import Decimal

import pytest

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


def _card_rows(lines):
    sec = ["Card Withdrawals"] + lines + ["Total Card Withdrawals 99.00"]
    return P._parse_section(sec, 2026, "2026-10", is_debit=True, card=True)


def test_card_withdrawals_section_parsed_as_debits():
    rows = _card_rows(["Oct05SAMPLE CARD ITEM 12.34-", "Oct06SAMPLE CARD ITEM 7.66-"])
    assert [r.amount for r in rows] == [Decimal("-12.34"), Decimal("-7.66")]


def test_four_sections_tie(monkeypatch):
    import ledger_agent.core.parsers.bank_x4_checking as m

    lines = (["Other Deposits", "Oct02SAMPLE DEP 100.00", "Total Other Deposits 100.00",
              "Other Withdrawals", "Oct03SAMPLE ITEM 10.00-", "Total Other Withdrawals 10.00",
              "Card Withdrawals", "Oct05SAMPLE CARD ITEM 12.34-",
              "Total Card Withdrawals 12.34", "Balance Summary"])
    monkeypatch.setattr(m, "_extract_lines_by_y", lambda _p: lines)
    monkeypatch.setattr(P, "_extract_period", lambda *_a: ("2026-10", 2026))
    monkeypatch.setattr(P, "_extract_balances", lambda *_a: (Decimal("0"), Decimal("77.66")))
    st = P.parse("x.pdf")
    assert sum(t.amount for t in st.transactions) == Decimal("77.66")
    assert st.snapshot.total_debits == Decimal("22.34")


def test_statement_without_card_section_unchanged():
    lines = ["Other Withdrawals", "Oct03SAMPLE ITEM 10.00-", "Total Other Withdrawals 10.00"]
    assert P._parse_section(lines, 2026, "2026-10", is_debit=True, card=True) == []
    assert len(P._parse_section(lines, 2026, "2026-10", is_debit=True)) == 1


def test_card_line_glued_amount_stays_unparsed():
    assert _card_rows(["Oct05SAMPLE CARD ITEM 4521512.34-"]) == []
