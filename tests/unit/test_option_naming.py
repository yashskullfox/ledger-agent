"""C-18: options are named by one canonical option ticker everywhere (synthetic)."""
from ledger_agent.core.accounting.wash_sale import _symbol_from_tags
from ledger_agent.core.parsers.base import is_option_instrument, normalize_instrument
from ledger_agent.core.parsers.broker_y_brokerage import BrokerYBrokerageParser
from ledger_agent.core.parsers.broker_z import BrokerZParser

CANON = "OPT1 260717 C 38"


def test_same_contract_same_name_across_forms():
    assert normalize_instrument("OPT1 17JUL26 38 C") == CANON
    assert normalize_instrument("OPT1260717C00038000") == CANON
    assert normalize_instrument("CALL OPT1 07/17/26 38.00") == CANON
    assert normalize_instrument(CANON) == CANON


def test_strike_and_expiry_distinguish():
    assert normalize_instrument("OPT1 17JUL26 37.5 P") == "OPT1 260717 P 37.5"
    assert normalize_instrument("OPT1 17JUL26 38 C") != normalize_instrument("OPT1 17JUL26 39 C")
    assert normalize_instrument("OPT1 17JUL26 38 C") != normalize_instrument("OPT1 21AUG26 38 C")


def test_stock_tickers_unchanged():
    for t in ("TICKER_SEC1", "ABC", "BRK.B"):
        assert normalize_instrument(t) == t
        assert not is_option_instrument(t)


def test_broker_z_position_and_trade_names():
    z = BrokerZParser()
    text = (
        "Open Positions\n"
        "OPT1 17JUL26 38 C -10 100 3.4900 -3,490.00 3.4680 -3,468.00 22.00\n"
        "Realized & Unrealized Performance Summary\n"
    )
    pos = z._parse_positions(text, "2026-06", 2026)
    assert pos and pos[0].symbol == CANON and pos[0].name == CANON
    trade_text = (
        "Trades\nSymbol Date/Time Quantity T. Price C. Price Proceeds Comm/Fee Basis "
        "Realized P/L MTM P/L Code\n"
        "Total OPT3 20MAR26 17 C -5 4,175.00 -3.52 -1,388.32 2,783.16 80.75\n"
    )
    trades = z._parse_trades(trade_text, "2026-03", 2026)
    assert trades and trades[0].symbol == "OPT3 260320 C 17"


def test_broker_y_sold_option_symbol():
    y = BrokerYBrokerageParser()
    text = ("s 07/10 CALL OPT1 07/17/26 38.00 You Sold Short-term gain: $10.00\n")  # redaction: allow
    trades = y._parse_trades(text, "2026-07", 2026)
    assert trades and trades[0].symbol == CANON
    stock = "s 07/10 ABCDEFG CORP 123456789 You Sold Short-term gain: $10.00\n"  # redaction: allow
    assert y._parse_trades(stock, "2026-07", 2026)[0].symbol == "ABCDEF"


def test_wash_sale_key():
    assert _symbol_from_tags(["short", "realised", CANON]) == CANON
    assert _symbol_from_tags(["short", "realised", "OPT1 17JUL26 38 C"]) == CANON
    assert _symbol_from_tags(["short", "realised", "ABC"]) == "ABC"
    # option is not conflated with its underlying
    assert _symbol_from_tags(["short", "realised", CANON]) != "OPT1"
    assert _symbol_from_tags(["long", "realised", "OPT1 260717 C 39"]) != CANON
