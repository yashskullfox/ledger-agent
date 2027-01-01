"""C-24: Broker Z holding term from the realised summary (synthetic text)."""
from __future__ import annotations

import pytest

from ledger_agent.core.parsers.broker_z import BrokerZParser, _realized_summary

_HEAD = """Realized & Unrealized Performance Summary
Realized Unrealized
Symbol Cost Adj. S/T Profit S/T Loss L/T Profit L/T Loss Total S/T Profit S/T Loss L/T Profit L/T Loss Total Total Code
Stocks
"""


def _row(symbol: str, st: str, lt: str, code: str = "") -> str:
    return f"{symbol} 0 {st} 0 {lt} 0 1 0 0 0 0 0 1 {code}".rstrip() + "\n"


def _text(rows: str, trade_code: str = "O", symbol: str = "ZZZQ") -> str:
    return (_HEAD + rows + "Trades\nSymbol Date/Time\n2031-03-04, 10:00:00\n"
            f"{symbol} -1 2 2 2 0 -1 1 0 {trade_code}\nCash Report\n")


def _term(text: str) -> str:
    (trade,) = BrokerZParser()._parse_trades(text, "2031-03", 2031)
    return trade.term


@pytest.mark.parametrize("st,lt,expected", [
    ("5", "0", "short"), ("0", "5", "long"), ("5", "5", "unknown"),
    ("0", "0", "unknown"), ("--", "5", "unknown"), ("5", "--", "unknown"),
])
def test_term_from_summary(st, lt, expected):
    assert _term(_text(_row("ZZZQ", st, lt))) == expected


def test_code_column_wins_and_missing_symbol_stays_unknown():
    assert _term(_text(_row("ZZZQ", "5", "0", "C"), trade_code="C;LT")) == "long"
    assert _term(_text(_row("YYYQ", "5", "0"))) == "unknown"
    assert _term(_text("")) == "unknown"


def test_unknown_column_order_is_not_read():
    text = _text(_row("ZZZQ", "5", "0")).replace("S/T Profit S/T Loss L/T", "L/T")
    assert _realized_summary(text)[1:] == (False, {})
    assert _term(text) == "unknown"


def test_option_contract_matches_trade_total_row():
    contract = "ZZZQ 17JAN31 100 C"
    text = (_HEAD + _row(contract, "0", "5", "C") + "Trades\nSymbol Date/Time\n"
            f"Total {contract} -1 2 0 -1 1 0\nCash Report\n")
    assert _term(text) == "long"
