"""C-24 trade holding-term diagnostic, structure only (run via goal_check --diag trade_term Y).

For each brokerage statement imported for a year: how many realised trades are booked with
no holding term, and the shape of the lines in the PDF's realised gain/loss section, so the
parser gap can be seen without seeing any statement content.

Every output line is built from integers, True/False, the statement period (validated as
YYYY-MM), known parser ids, token classes and allowlisted generic words.  No line text,
amounts, dates, names, tickers or paths are printed; exceptions print the type only.  The
database is opened read-only.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import logging
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
SCRIPTS = Path(__file__).resolve().parent

PARSER_IDS = ("broker_y_brokerage", "broker_z")

# Generic brokerage-statement vocabulary; added to the tie-out allowlist (own module copy).
TRADE_WORDS = frozenset((
    "trades trade realized realised unrealized unrealised gain gains loss losses short long "
    "term proceeds cost basis symbol date time quantity price code codes commission comm fee "
    "security name sold bought acquired value market wash sale stocks stock options option "
    "equity equities forex dividends interest cash report open positions financial "
    "instrument description amount settlement closing lot lots adjustment net performance "
    "mark to month year of in information corporate actions withholding tax you"
).split())

_DATE_PREFIX_RE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{2}/\d{2}(?:/\d{2,4})?")
_FULL_DATE_RE = re.compile(r"(?<![\d/])(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)(?![\d/])")
_TERM_RE = re.compile(r"\b(?:short|long|term|st|lt)\b", re.IGNORECASE)
_PERIOD_RE = re.compile(r"\d{4}-\d{2}")
_SECTION_END_RE = re.compile(
    r"^(?:Dividends|Fees|Cash Report|Open Positions|Financial Instrument)", re.IGNORECASE)
_MAX_SHAPE_LINES = 40
_MAX_FALLBACK_SPAN = 60


@contextlib.contextmanager
def _silenced():
    sink = io.StringIO()
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            yield
    finally:
        logging.disable(previous)


def _load_helpers():
    """A private copy of tieout_diag with the brokerage words added to its allowlist."""
    spec = importlib.util.spec_from_file_location("_trade_term_tieout",
                                                  SCRIPTS / "tieout_diag.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.HEADER_WORDS = mod.HEADER_WORDS | TRADE_WORDS
    mod._MAX_WORD = max(len(w) for w in mod.HEADER_WORDS)
    return mod


def _query(db_path: Path, sql: str, args: tuple) -> list[tuple]:
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    try:
        return [tuple(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _statements(db_path: Path, year: int) -> list[tuple[str, str, str, str]]:
    marks = ",".join("?" for _ in PARSER_IDS)
    return _query(
        db_path,
        "SELECT parser_id, statement_period, account_id, source_file FROM imported_statements"
        f" WHERE parser_id IN ({marks}) AND statement_period LIKE ?"
        " ORDER BY parser_id, statement_period, account_id",
        (*PARSER_IDS, f"{year}-%"))


def _db_counts(db_path: Path, account_id: str, period: str) -> tuple[int, int]:
    trades = unknown = 0
    for (raw,) in _query(db_path, "SELECT tags FROM transactions WHERE account_id=?"
                                  " AND statement_period=?", (account_id, period)):
        try:
            tags = json.loads(raw or "[]")
        except ValueError:
            continue
        if "realised" in tags:
            trades += 1
            unknown += "term_unknown" in tags
    return trades, unknown


def _masked_account(db_path: Path, account_id: str) -> str:
    rows = _query(db_path, "SELECT account_number_masked FROM accounts WHERE id=?",
                  (account_id,))
    return str(rows[0][0]) if rows and rows[0][0] else ""


def _parser_section(parser_cls, lines: list[str]) -> set[int]:
    """Line indexes the parser itself reads trades from (empty if it finds nothing)."""
    idx: set[int] = set()
    if parser_cls.PARSER_ID == "broker_z":
        start = next((i for i, ln in enumerate(lines) if re.search(r"Trades", ln, re.I)), None)
        if start is not None:
            for i in range(start + 1, len(lines)):
                if _SECTION_END_RE.match(lines[i]):
                    break
                idx.add(i)
    else:
        for i, ln in enumerate(lines):
            if parser_cls._SOLD_LINE_RE.match(ln.strip()):
                idx.update(range(i, min(i + 4, len(lines))))
    return idx


def _header_section(helpers, lines: list[str]) -> set[int]:
    """Lines following a realised / trades / gain-loss heading (catches a changed layout)."""
    wanted = {"trades", "realized", "realised", "gain", "gains"}
    idx: set[int] = set()
    for i, ln in enumerate(lines):
        words = helpers.header_words(ln)
        if words and wanted & set(words):
            for j in range(i + 1, min(i + 1 + _MAX_FALLBACK_SPAN, len(lines))):
                if _SECTION_END_RE.match(lines[j]):
                    break
                idx.add(j)
    return idx


def _parser_match(parser_cls, line: str) -> str:
    s = line.strip()
    if parser_cls.PARSER_ID == "broker_z":
        for name, rx in (("detail", parser_cls._TRADE_DETAIL_RE),
                         ("option_total", parser_cls._OPTION_TRADE_TOTAL_RE),
                         ("fallback", parser_cls._TRADE_RE)):
            if rx.match(s):
                return name
    else:
        if parser_cls._SOLD_LINE_RE.match(s):
            return "sold"
        if parser_cls._GL_RE.search(s):
            return "gl_label"
    return "none"


def _code_flags(line: str) -> tuple[bool, bool, bool]:
    """(has a trailing code column, code has LT, code has ST)."""
    m = re.search(r"\s([A-Z]{1,4}(?:;[A-Z]{1,4})*)$", line.rstrip())
    tokens = set(m.group(1).split(";")) if m else set()
    return bool(m), "LT" in tokens, "ST" in tokens


def _compact(shape: str) -> str:
    """Shorter class names with runs counted (AMTx3), so a line fits the output limit."""
    toks = shape.replace("AMT_BARE", "AMT").replace("NEG_LEAD", "NEG").split()
    runs: list[list] = []
    for t in toks:
        if runs and runs[-1][0] == t:
            runs[-1][1] += 1
        else:
            runs.append([t, 1])
    return " ".join(t if n == 1 else f"{t}x{n}" for t, n in runs)[:75]


def _line_key(helpers, parser_cls, line: str, withheld) -> str | None:
    """Structure-only description of one section line."""
    s = line.strip()
    if not s:
        return None
    words = helpers.header_words(s)
    if words:
        shown = ("[withheld]" if withheld is None else
                 " ".join("[withheld]" if w in withheld else w for w in words))
        return f"header={shown[:120]}"
    shape = _compact(helpers.line_shape(s, _DATE_PREFIX_RE))
    code, lt, st = _code_flags(s)
    return (f"shape={shape} match={_parser_match(parser_cls, s)} "
            f"has_term_word={bool(_TERM_RE.search(s))} "
            f"has_date_pair={len(_FULL_DATE_RE.findall(s)) >= 2} "
            f"code={code} lt={lt} st={st}")


def _analyse(helpers, parser_cls, text: str, period: str, withheld) -> dict:
    lines = text.splitlines()
    year = int(period[:4])
    section = _parser_section(parser_cls, lines)
    from_parser = bool(section)
    section |= _header_section(helpers, lines)
    keys: Counter = Counter()
    for i in sorted(section):
        key = _line_key(helpers, parser_cls, lines[i], withheld)
        if key:
            keys[key] += 1
    try:
        trades = parser_cls()._parse_trades(text, period, year)
        reparse = (len(trades), sum(t.term not in ("short", "long") for t in trades))
    except Exception:  # noqa: BLE001 - reported as unavailable
        reparse = None
    return {"lines": len(lines), "section_lines": len(section), "parser_section": from_parser,
            "term_word_lines": sum(1 for ln in lines if _TERM_RE.search(ln)),
            "reparse": reparse, "keys": keys}


def _summary_lines(parser_cls, text: str, period: str, n: int) -> list[str]:
    """Broker Z realised summary: presence, columns and each traded symbol's ST/LT state."""
    from ledger_agent.core.parsers.broker_z import _SUMMARY_HEAD_RE, _realized_summary

    present, columns, rows = _realized_summary(text)
    present = present or any(_SUMMARY_HEAD_RE.match(ln.strip()) for ln in text.splitlines())
    out = [f"stmt={n} realized_summary={present} st_col={columns} lt_col={columns} "
           f"symbols={len(rows)}"]
    trades = parser_cls()._parse_trades(text, period, int(period[:4]))
    for k, symbol in enumerate(dict.fromkeys(t.symbol for t in trades), 1):
        st, lt = rows.get(symbol, ("missing", "missing"))
        out.append(f"stmt={n} sym_idx={k} st={st} lt={lt}")
    return out


def diagnose(db_path: Path, fiscal_year: int,
             pdf_roots: tuple[Path, ...] = ()) -> list[str]:
    """Structure-only lines for every brokerage statement in ``fiscal_year``."""
    year = int(fiscal_year)
    head = f"FY{year} trade_term-diag:"
    try:
        with _silenced():
            import ledger_agent.core.parsers  # noqa: F401  (registers parsers)
            from ledger_agent.core import statement_locator
            from ledger_agent.core.parsers.registry import ParserRegistry

            helpers = _load_helpers()
            stmts = _statements(Path(db_path), year)
            withheld = helpers.withheld_words()
    except Exception as exc:  # noqa: BLE001 - type only
        return [f"{head} unavailable ({type(exc).__name__})"]

    out = [f"{head} statements={len(stmts)}"]
    seen: dict[tuple[str, bool], set[str]] = {}
    for n, (parser_id, period, acct, src) in enumerate(stmts, 1):
        if parser_id not in PARSER_IDS or not _PERIOD_RE.fullmatch(period):
            out.append(f"stmt={n} skipped=True")
            continue
        tag = f"stmt={n} period={period}"
        try:
            with _silenced():
                parser_cls = ParserRegistry.get(parser_id)
                trades, unknown = _db_counts(Path(db_path), acct, period)
                found = statement_locator.find_statement(
                    parser_cls, period, _masked_account(Path(db_path), acct), src, pdf_roots)
            out.append(f"{tag} parser={parser_id} trades={trades} term_unknown={unknown} "
                       f"pdf_found={found is not None}")
            if found is None:
                continue
            with _silenced():
                text = parser_cls.extract_text(found)
                info = _analyse(helpers, parser_cls, text, period, withheld)
                summary = (_summary_lines(parser_cls, text, period, n)
                           if parser_id == "broker_z" else [])
        except Exception as exc:  # noqa: BLE001 - type only
            out.append(f"{tag} unreadable ({type(exc).__name__})")
            continue
        out.extend(summary)
        reparse = info["reparse"]
        out.append(f"{tag} lines={info['lines']} section_lines={info['section_lines']} "
                   f"parser_section={info['parser_section']} "
                   f"term_word_lines={info['term_word_lines']}")
        out.append(f"{tag} reparse_trades={reparse[0] if reparse else '?'} "
                   f"reparse_term_unknown={reparse[1] if reparse else '?'}")
        ranked = info["keys"].most_common()
        for key, count in ranked[:_MAX_SHAPE_LINES]:
            out.append(f"{tag} n={count} {key}")
        if len(ranked) > _MAX_SHAPE_LINES:
            out.append(f"{tag} more_shapes={len(ranked) - _MAX_SHAPE_LINES}")
        seen.setdefault((parser_id, unknown > 0), set()).update(info["keys"])

    # Months with unknown terms against months without, per parser.
    for parser_id in PARSER_IDS:
        bad, good = seen.get((parser_id, True)), seen.get((parser_id, False))
        if bad is None or good is None:
            continue
        for group, keys in (("unknown", bad - good), ("known", good - bad)):
            out.append(f"compare parser={parser_id} only_in={group} count={len(keys)}")
            for key in sorted(keys)[:_MAX_SHAPE_LINES]:
                out.append(f"compare only_in={group} {key}"[:200])
    return out


if __name__ == "__main__":
    print("run via: scripts/goal_check.py --diag trade_term YEAR")
