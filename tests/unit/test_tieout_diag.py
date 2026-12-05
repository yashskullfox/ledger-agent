"""R-12: scripts/tieout_diag.py structure-only diagnostic. Synthetic data only."""
from __future__ import annotations

import importlib.util
import re
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("tieout_diag_ut",
                                                  ROOT / "scripts" / "tieout_diag.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


td = _load()

SECRET = "ZORBLAX"
FAKE_LINES = [
    "Statement for QUUXCORP LLC",
    "Other Deposits",
    "Jun03Ext Tfr DepositTRN #= 99887766~$1,234.56",  # redaction: allow
    "Total Other Deposits",
    "Daily Balance Summary",                      # allowlist header, parser misses it
    f"Jun05{SECRET} PAYMENT TO JOHN SMITH$777.77-",  # redaction: allow
    "Jun06Debit Card Purchases$88.88-",  # redaction: allow
    "Electronic Debits",                          # allowlist header, parser misses it
    f"Jun09ACH {SECRET} WITHDRAWAL$4,321.09-",  # redaction: allow
    "Jun10Another unparsed row 555.55",
    "Account Summary Page 3 of 4",                # not an allowlist header (digits)
]


@pytest.fixture(autouse=True)
def _no_real_denylist(monkeypatch):
    monkeypatch.setattr(td, "_denylist_tokens", lambda: [])


def _make_db(tmp: Path, src: Path, tie: bool) -> Path:
    db = tmp / "t.db"
    c = sqlite3.connect(db)
    c.executescript("""
    CREATE TABLE accounts(id TEXT, account_type TEXT, institution TEXT,
                          account_number_masked TEXT);
    CREATE TABLE account_snapshots(account_id TEXT, statement_period TEXT,
                                   beginning_balance TEXT, ending_balance TEXT);
    CREATE TABLE transactions(id INTEGER PRIMARY KEY, account_id TEXT, statement_period TEXT,
                              date TEXT, description TEXT, amount TEXT);
    CREATE TABLE imported_statements(id TEXT, source_file TEXT, parser_id TEXT,
                                     account_id TEXT, statement_period TEXT, imported_at TEXT);
    """)
    c.execute("INSERT INTO accounts VALUES('a1','checking','X','x')")
    c.execute("INSERT INTO account_snapshots VALUES('a1','2026-06','100.00',?)",
              ("100.00" if tie else "50.00",))
    c.execute("INSERT INTO imported_statements VALUES('i',?,'bank_x4_checking','a1',"
              "'2026-06','t')", (str(src),))
    c.commit()
    c.close()
    return db


def test_counts_and_no_leak(tmp_path, monkeypatch):
    src = tmp_path / "fake.pdf"
    src.write_bytes(b"x")
    db = _make_db(tmp_path, src, tie=False)
    monkeypatch.setattr(td, "_read_pdf", lambda p: (FAKE_LINES, 4))
    out = td.diagnose(db, 2026, "bank_x4_checking")
    text = "\n".join(out)
    assert "statements=1 breaks=1" in text
    assert "tie=False exists=True" in text
    assert "pages=4 lines=11 date_lines=5 parsed=1 unparsed_amount_lines=4" in text
    assert "header=daily balance summary parser_pattern=none unparsed_amount_lines=2" in text
    assert "header=electronic debits parser_pattern=none unparsed_amount_lines=2" in text
    assert "header=other deposits parser_pattern=start" in text
    assert "header=total other deposits parser_pattern=end" in text
    assert SECRET not in text and "QUUX" not in text and "SMITH" not in text
    assert str(src) not in text and "tmp" not in text


def test_every_word_allowlisted_and_digits_limited(tmp_path, monkeypatch):
    src = tmp_path / "fake.pdf"
    src.write_bytes(b"x")
    db = _make_db(tmp_path, src, tie=True)
    monkeypatch.setattr(td, "_read_pdf", lambda p: (FAKE_LINES, 1))
    out = td.diagnose(db, 2026, "bank_x4_checking")
    assert any("tie=True" in ln for ln in out)
    fixed = {"fy", "withheld", "words", "tieout", "diag", "statements", "breaks", "stmt", "period", "tie", "exists",
             "true", "false", "pages", "lines", "date", "parsed", "unparsed", "amount",
             "before", "first", "header", "parser", "pattern", "start", "end", "none",
             "index", "shape", "total", "date", "amt", "neg", "num", "words", "punct", "split",
             "more", "section", "match", "eq", "opening", "closing", "gap", "dep", "sum", "wd",
             "sec", "prev", "dated", "no", "diff", "sign", "one", "two", "at", "tokens", "plus",
             "minus", "line", "prev", "grouping", "ok", "reparse", "dollar", "bare", "trail", "lead", "paren"}
    for ln in out:
        for w in re.findall(r"[A-Za-z]+", ln):
            assert w.lower() in fixed | td.HEADER_WORDS, ln
        # digits only as integers after '=' or in the period/FY
        assert not re.search(r"\d+\.\d|\$", ln)


def test_fuzz_fake_lines_never_in_output(tmp_path, monkeypatch):
    src = tmp_path / "fake.pdf"
    src.write_bytes(b"x")
    db = _make_db(tmp_path, src, tie=False)
    fuzz = [f"Jan0{i}Pay {n} Q{i}$9{i}87.65-" for i, n in enumerate(
        ["Alice Wonder", "Bob Builder", "ACME Holdings", "Zed 4411 Corp"])]
    fuzz += ["Alice Wonder Withdrawals", "Withdrawals 2024", "ACH Deposits and Alice",
             "Withdrawalsdeposits", "9999.99", "xyzzy fees"]
    monkeypatch.setattr(td, "_read_pdf", lambda p: (fuzz, 1))
    text = "\n".join(td.diagnose(db, 2026, "bank_x4_checking"))
    for tok in ("Alice", "Wonder", "Bob", "Builder", "ACME", "Holdings", "Zed", "4411",
                "9999", "xyzzy", "87.65", "Corp", "2024"):
        assert tok not in text
    assert "header=withdrawalsdeposits" not in text
    assert "header=withdrawals deposits" in text


def test_missing_pdf_and_exception_type_only(tmp_path, monkeypatch):
    db = _make_db(tmp_path, tmp_path / "gone.pdf", tie=False)
    out = td.diagnose(db, 2026, "bank_x4_checking")
    assert "exists=False" in "\n".join(out) and "gone" not in "\n".join(out)

    (tmp_path / "gone.pdf").write_bytes(b"x")

    def boom(p):
        raise ValueError("secret detail 123")

    monkeypatch.setattr(td, "_read_pdf", boom)
    text = "\n".join(td.diagnose(db, 2026, "bank_x4_checking"))
    assert "unreadable (ValueError)" in text and "secret" not in text
    assert td.diagnose(db, 2026, "nope") == ["FY2026 tieout-diag: unsupported parser"]


def test_header_words():
    assert td.header_words("OtherWithdrawals") == ["other", "withdrawals"]
    assert td.header_words("Other Withdrawals") == ["other", "withdrawals"]
    assert td.header_words("Withdrawals 2024") is None
    assert td.header_words("Alice Deposits") is None


def _run_with_tokens(tmp_path, monkeypatch, tokens):
    tmp_path = tmp_path / str(len(list(tmp_path.iterdir())))
    tmp_path.mkdir()
    src = tmp_path / "fake.pdf"
    src.write_bytes(b"x")
    db = _make_db(tmp_path, src, tie=False)
    monkeypatch.setattr(td, "_denylist_tokens", lambda: tokens)
    monkeypatch.setattr(td, "_read_pdf", lambda p: (FAKE_LINES, 1))
    return td.diagnose(db, 2026, "bank_x4_checking")


def test_denylisted_word_is_withheld(tmp_path, monkeypatch):
    out = _run_with_tokens(tmp_path, monkeypatch, ["withdrawals"])
    text = "\n".join(out)
    assert "withdrawals" not in text.lower()
    assert "header_words_withheld=1" in text
    out2 = _run_with_tokens(tmp_path, monkeypatch, ["summary"])
    text2 = "\n".join(out2)
    assert "header=daily balance [withheld]" in text2
    assert "summary" not in text2.lower()
    assert "header=electronic debits" in text2


def test_denylist_unavailable_fails_closed(tmp_path, monkeypatch):
    out = _run_with_tokens(tmp_path, monkeypatch, None)
    text = "\n".join(out)
    assert "header=[withheld] " in text
    assert not re.search(r"header=\S*[a-z]{3}", text.replace("[withheld]", ""))
    assert "deposits" not in text.lower() and "debits" not in text.lower()


def test_goal_check_charset_accepts_withheld():
    spec = importlib.util.spec_from_file_location("gc_ut", ROOT / "scripts" / "goal_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._DIAG_LINE.fullmatch("stmt=1 period=2026-06 header=other [withheld] "
                                    "parser_pattern=none unparsed_amount_lines=0")


_DATE = re.compile(r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s*(\d{1,2})(?!\d)",
                   re.IGNORECASE)


def test_line_shape_classes():
    assert td.line_shape("Jun05FOO BAR$1.00-", _DATE) == "DATE WORDS AMT_DOLLAR NEG_TRAIL"  # redaction: allow
    assert td.line_shape("Jun05FOO BAR 1.00", _DATE) == "DATE WORDS AMT_BARE"
    assert td.line_shape("FOO 12 (3.50) 4.00", _DATE) == "WORDS NUM NEG_PAREN AMT_BARE AMT_BARE"
    assert td.line_shape("-5.00 FOO, #BAR 9.99", _DATE, split=True) == \
        "SPLIT NEG_LEAD AMT_BARE WORDS PUNCT WORDS AMT_BARE"


def test_total_line():
    assert td.is_total_line("Total Other Withdrawals 12.00")
    assert not td.is_total_line("Total ZORBLAX 12.00")
    assert not td.is_total_line("Jun05 FOO 12.00")


def test_shapes_in_output_no_leak(tmp_path, monkeypatch):
    src = tmp_path / "fake.pdf"
    src.write_bytes(b"x")
    db = _make_db(tmp_path, src, tie=False)
    lines = ["Other Withdrawals",
             "Jun05Debit Card Purchases$88.88-",  # redaction: allow
             f"{SECRET} continuation 12.34",
             f"Jun06{SECRET} 5.00 trailing",
             "Total Other Withdrawals 100.00"]
    monkeypatch.setattr(td, "_read_pdf", lambda p: (lines, 1))
    out = td.diagnose(db, 2026, "bank_x4_checking")
    text = "\n".join(out)
    assert "shape=SPLIT WORDS AMT_BARE total=False" in text
    assert "shape=DATE WORDS AMT_BARE WORDS total=False" in text
    assert "total=True" in text
    assert SECRET not in text


def test_line_shape_amount_forms():
    assert td.line_shape("Jun05FOO -$1.00", _DATE) == "DATE WORDS NEG_LEAD AMT_DOLLAR"  # redaction: allow
    assert td.line_shape("Jun05FOO $ 1.00-", _DATE) == "DATE WORDS DOLLAR AMT_BARE NEG_TRAIL"
    assert td.line_shape("Jun05FOO ($1.00)", _DATE) == "DATE WORDS NEG_PAREN AMT_DOLLAR"  # redaction: allow
    assert td.line_shape("Jun05FOO $", _DATE) == "DATE WORDS DOLLAR"


def test_reparse_tie_bool(monkeypatch):
    import ledger_agent.core.parsers  # noqa: F401
    from ledger_agent.core.parsers.registry import ParserRegistry
    cls = ParserRegistry.get("bank_x4_checking")
    lines = ["Beginning Balance on Jun 1 $100.00", "Ending Balance on Jun 30 $70.00",  # redaction: allow
             "Other Withdrawals", "Jun05FOO 30.00-", "Total Other Withdrawals"]
    assert td._analyse(cls, lines, "2026-06")["reparse_tie"] is True
    lines[3] = "Jun05FOO"
    assert td._analyse(cls, lines, "2026-06")["reparse_tie"] is False


def _cls():
    import ledger_agent.core.parsers  # noqa: F401
    from ledger_agent.core.parsers.registry import ParserRegistry
    return ParserRegistry.get("bank_x4_checking")


def test_eq_tags_and_section_match():
    lines = ["Beginning Balance on Jun 1 $100.00", "Ending Balance on Jun 30 $60.00",  # redaction: allow
             "Other Withdrawals", "Jun05FOO 30.00-", "Jun06BAR", "BAR CONT 10.00",
             "Total Other Withdrawals 41.00", "Balance 41.00", "Balance 100.00", "Balance 40.00 x", "Balance 7.77"]
    info = td._analyse(_cls(), lines, "2026-06")
    assert info["reparse_tie"] is True
    assert info["section_match"][0] is False
    eqs = [(sh[3], sh[4]) for sh in info["shapes"]]
    assert ("sec_total", False) in eqs and ("opening", False) in eqs
    assert ("wd_sum", False) in eqs and ("none", False) in eqs
    assert all(sh[3] != "gap" for sh in info["shapes"])


def test_prev_dated_no_amount_flag():
    lines = ["Other Withdrawals", "Jun05FOO", "ZORBLAX 5.00 trailing", "Total Other Withdrawals"]
    info = td._analyse(_cls(), lines, "2026-06")
    assert [sh[4] for sh in info["shapes"]] == [True]


def test_wrapped_two_line_transaction_joined():
    cls = _cls()
    p = cls()
    sec = ["Other Withdrawals", "Jun05SAMPLE ITEM", "CONTINUED 12.34-", "Total Other Withdrawals 12.34"]
    rows = p._parse_section(sec, 2026, "2026-06", is_debit=True)
    assert len(rows) == 1 and str(rows[0].amount) == "-12.34"
    # negatives: totals and undated lines stay unparsed
    assert p._parse_section(["Other Withdrawals", "Jun05SAMPLE ITEM", "Total 12.34-",
                             "Total Other Withdrawals"], 2026, "2026-06", is_debit=True) == []
    assert p._parse_section(["Other Withdrawals", "SAMPLE ITEM", "CONTINUED 12.34-",
                             "Total Other Withdrawals"], 2026, "2026-06", is_debit=True) == []
    assert p._parse_section(["Other Withdrawals", "Jun05SAMPLE ITEM", "Jun06OTHER",
                             "Total Other Withdrawals"], 2026, "2026-06", is_debit=True) == []
    info = td._analyse(cls, sec, "2026-06")
    assert info["unparsed"] == 1  # only the total line


def test_zero_targets_skipped_and_section_diff():
    lines = ["Beginning Balance on Jun 1 $100.00", "Ending Balance on Jun 30 $60.00",  # redaction: allow
             "Other Withdrawals", "Jun05FOO 30.00-", "Jun06BAR 7.00-",
             "Total Other Withdrawals 47.00", "Zero 0.00", "Extra 10.00 y"]
    info = td._analyse(_cls(), lines, "2026-06")
    # dep_sum is zero: the zero line must not be tagged as it
    assert [sh[3] for sh in info["shapes"] if sh[3] == "dep_sum"] == []
    di, parsed = info["section_diff"][0]
    assert di["sign"] == "minus"            # parsed 37 < total 47
    assert di["one"] is False and di["two"] is False
    assert di["line_at"] == "1" and di["sum_at"] == "1"   # the 10.00 line, under header 1
    assert [p[1] for p in parsed] == [1, 1]
    assert info["section_diff"][1] is None or info["section_diff"][1][0]["sign"] == "none"


def test_section_diff_lines_in_output_no_leak(tmp_path, monkeypatch):
    src = tmp_path / "fake.pdf"
    src.write_bytes(b"x")
    db = _make_db(tmp_path, src, tie=False)
    lines = ["Other Withdrawals", "Jun05FOO 30.00-", "Total Other Withdrawals 99.00"]
    monkeypatch.setattr(td, "_read_pdf", lambda p: (lines, 1))
    text = "\n".join(td.diagnose(db, 2026, "bank_x4_checking"))
    assert "amt_prev=space amt_grouping_ok=True" in text
    assert "section_diff_sign=minus" in text and "parsed_shape=DATE WORDS AMT_BARE" in text
    assert "30.00" not in text and "99.00" not in text


def test_glued_reference_and_bare_amount_not_misread():
    p = _cls()()
    sec = lambda ln: p._parse_section(["Other Withdrawals", ln, "Total Other Withdrawals"],  # noqa: E731
                                      2026, "2026-06", is_debit=True)
    assert sec("Jun05SAMPLE REF56781,234.56-") == []       # reference digits touch the amount
    assert sec("Jun05SAMPLE REF 5678 1,234.56-")[0].amount == Decimal("-1234.56")
    assert sec("Jun05SAMPLE 12,34.56-") == [] and sec("Jun05SAMPLE 1234.56-") == []
    assert sec("Jun05SAMPLE $1234.56-")[0].amount == Decimal("-1234.56")   # $ form keeps old leniency  # redaction: allow
    assert td._amount_context(p._TX_RE.match("Jun05SAMPLE REF 1,234.56-"),
                              "Jun05SAMPLE REF 1,234.56-") == ("space", True)
    assert td._amount_context(p._TX_RE.match("Jun05SAMPLE $1234.56-"),  # redaction: allow
                              "Jun05SAMPLE $1234.56-") == ("punct", False)  # redaction: allow


def _chars(spec):
    """spec: list of (text, gap_before); each glyph is 5 wide."""
    out, x = [], 0.0
    for text, gap in spec:
        x += gap
        out.append({"text": text, "x0": x, "x1": x + 5.0})
        x += 5.0
    return out


def test_join_chars_splits_digit_to_amount_gap_only():
    from ledger_agent.core.parsers import bank_x4_checking as m
    cls = _cls()
    glued = [("J", 0), ("u", 0), ("n", 0), ("0", 0), ("5", 0), ("A", 0), ("B", 0), ("7", 0),
             ("8", 0), ("1", 6), (",", 0), ("2", 0), ("3", 0), ("4", 0), (".", 0), ("5", 0),
             ("6", 0), ("-", 0)]
    line = m._join_chars(_chars(glued))
    assert line == "Jun05AB78 1,234.56-"
    rows = cls()._parse_section(["Other Withdrawals", line, "Total Other Withdrawals"],
                                2026, "2026-06", is_debit=True)
    assert len(rows) == 1 and rows[0].amount == Decimal("-1234.56")
    # gapless run: no split, and the grouping rule leaves it unparsed
    tight = [(c, 0) for c, _ in glued]
    assert m._join_chars(_chars(tight)) == "Jun05AB781,234.56-"
    # letter -> digit never splits, even with a gap (dates stay glued)
    assert m._join_chars(_chars([("n", 0), ("0", 6), ("5", 0)])) == "n05"
    # digit -> letter never splits
    assert m._join_chars(_chars([("5", 0), ("A", 6)])) == "5A"


def test_customer_deposit_with_and_without_spaces():
    p = _cls()()
    for ln in ("Jun051234567890123.45", "Jun05 1234567890 123.45", "Jun05  1234567890123.45"):  # redaction: allow
        rows = p._parse_customer_deposits(["Customer Deposits", ln, "Total Customer Deposits"],
                                          2026, "2026-06")
        assert len(rows) == 1 and rows[0].amount == Decimal("123.45")


def test_sec_diff_eq_tag():
    lines = ["Beginning Balance on Jun 1 $100.00", "Ending Balance on Jun 30 $60.00",  # redaction: allow
             "Other Withdrawals", "Jun05FOO 30.00-", "Total Other Withdrawals 47.00",
             "Odd 17.00 y"]
    info = td._analyse(_cls(), lines, "2026-06")
    assert [sh[3] for sh in info["shapes"]][-1] == "sec_diff"
