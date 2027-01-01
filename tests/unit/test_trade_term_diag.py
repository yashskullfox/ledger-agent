"""C-24 trade_term diagnostic: structure-only output over synthetic data."""
from __future__ import annotations

import importlib.util
import json
import logging
import re
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_t_{name}", REPO / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


diag = _load("trade_term_diag")

_KNOWN = """Trades
Symbol Date/Time Quantity Price Proceeds Basis Realized Code
2031-03-04, 10:00:00
ZZZQ -10 11.11 11.11 111.10 -1.00 -90.00 20.10 0.00 C;LT
Cash Report
"""
_UNKNOWN = """Trades
Symbol Date/Time Quantity Price Proceeds Basis Realized Code
2031-04-04, 10:00:00
ZZZQ -10 11.11 11.11 111.10 -1.00 -90.00 20.10 0.00 C
ZZZQ 01/02/30 03/04/31 Zorblatt Holdings 77.77 Long Term
Cash Report
"""


@pytest.fixture
def setup(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE imported_statements(parser_id, statement_period, account_id,"
        " source_file);"
        "CREATE TABLE accounts(id, account_number_masked);"
        "CREATE TABLE transactions(account_id, statement_period, tags);")
    for period, tags in (("2031-03", ["long", "realised", "ZZZQ"]),
                         ("2031-04", ["short", "realised", "ZZZQ", "term_unknown"])):
        pdf = tmp_path / f"{period}.pdf"
        pdf.write_text("x")
        conn.execute("INSERT INTO imported_statements VALUES('broker_z',?,'a1',?)",
                     (period, str(pdf)))
        conn.execute("INSERT INTO transactions VALUES('a1',?,?)", (period, json.dumps(tags)))
    conn.commit()
    conn.close()

    from ledger_agent.core.parsers.broker_z import BrokerZParser

    monkeypatch.setattr(BrokerZParser, "extract_text", staticmethod(
        lambda path: _KNOWN if "2031-03" in str(path) else _UNKNOWN))
    return db


def test_counts_shapes_and_booleans(setup):
    out = diag.diagnose(setup, 2031)
    text = "\n".join(out)
    assert "FY2031 trade_term-diag: statements=2" in out
    assert "period=2031-03 parser=broker_z trades=1 term_unknown=0 pdf_found=True" in text
    assert "period=2031-04 parser=broker_z trades=1 term_unknown=1 pdf_found=True" in text
    assert "reparse_trades=1 reparse_term_unknown=0" in text
    assert "reparse_trades=1 reparse_term_unknown=1" in text
    assert "match=detail has_term_word=True has_date_pair=False code=True lt=True" in text
    assert re.search(r"has_term_word=True has_date_pair=True", text)
    assert "compare parser=broker_z only_in=unknown" in text


def test_output_has_no_statement_content(setup):
    previous = logging.root.manager.disable  # goal_check disables logging on import
    try:
        goal_check = _load("goal_check")
    finally:
        logging.disable(previous)
    out = diag.diagnose(setup, 2031)
    assert [ln for ln in out if not goal_check._DIAG_LINE.fullmatch(ln)] == []
    text = "\n".join(out)
    for secret in ("ZZZQ", "Zorblatt", "zorblatt", "111.10", "77.77", "20.10", "01/02"):
        assert secret not in text


def test_broker_y_sold_lines(monkeypatch):
    from ledger_agent.core.parsers.broker_y_brokerage import BrokerYBrokerageParser

    helpers = diag._load_helpers()
    text = ("s 03/04 ZORBLATT CORP You Sold -1.000 11.11 22.22\n"  # redaction: allow
            "Short-term gain: $3.33\n")  # redaction: allow
    info = diag._analyse(helpers, BrokerYBrokerageParser, text, "2031-03", frozenset())
    assert info["reparse"] == (1, 0)
    assert info["parser_section"] is True
    joined = "\n".join(info["keys"])
    assert "match=sold" in joined and "match=gl_label has_term_word=True" in joined
    assert "ZORBLATT" not in joined


def test_missing_pdf_and_bad_db(tmp_path, setup, monkeypatch):
    from ledger_agent.core import statement_locator

    monkeypatch.setattr(statement_locator, "find_statement", lambda *a, **k: None)
    assert any("pdf_found=False" in ln for ln in diag.diagnose(setup, 2031))
    assert diag.diagnose(tmp_path / "none.db", 2031) == [
        "FY2031 trade_term-diag: unavailable (OperationalError)"]


def test_broker_z_summary_lines():
    from ledger_agent.core.parsers.broker_z import BrokerZParser

    text = ("Realized & Unrealized Performance Summary\n"
            "Symbol S/T Profit S/T Loss L/T Profit L/T Loss\n"
            "ZZZQ 0 5 0 0 0 1 0 0 0 0 0 1\n"  # redaction: allow
            "Trades\n2031-03-04, 10:00:00\nZZZQ -1 2 2 2 0 -1 1 0 O\n")  # redaction: allow
    assert diag._summary_lines(BrokerZParser, text, "2031-03", 3) == [
        "stmt=3 realized_summary=True st_col=True lt_col=True symbols=1",
        "stmt=3 sym_idx=1 st=nonzero lt=zero",
    ]
