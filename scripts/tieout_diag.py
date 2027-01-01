"""R-12 tie-out break diagnostic, structure only (OWNER-RUN via goal_check --tieout-diag).

For each statement of a parser in a year, reports where the parser's section handling
loses lines.  Every output line is built only from integers, True/False, the statement
period (validated as YYYY-MM) and words from a fixed allowlist.  No raw line text,
digits from the PDF, amounts, dates, names or paths are ever printed; exceptions print
the type only.  The database is opened read-only (via tieout_report.find_breaks and
SQLite mode=ro).
"""
from __future__ import annotations

import contextlib
import io
import re
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
SCRIPTS = Path(__file__).resolve().parent

HEADER_WORDS = frozenset((
    "deposits withdrawals debits credits checks check electronic ach card purchases fees "  # redaction: allow
    "charges service payments transfers other additions subtractions summary balance daily "
    "beginning ending total account activity and paid"
).split())
_MAX_WORD = max(len(w) for w in HEADER_WORDS)
_AMOUNT_RE = re.compile(r"\d[\d,]*\.\d{2}")
_PERIOD_RE = re.compile(r"\d{4}-\d{2}")
_LETTERS_RE = re.compile(r"[A-Za-z][A-Za-z ,&/-]*")


@contextlib.contextmanager
def _silenced():
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        yield


def _segment(letters: str) -> list[str] | None:
    """Split a letters-only string into allowlist words (PDF lines often lose spaces)."""
    n = len(letters)
    best: list[list[str] | None] = [None] * (n + 1)
    best[0] = []
    for i in range(1, n + 1):
        for j in range(max(0, i - _MAX_WORD), i):
            if best[j] is not None and letters[j:i] in HEADER_WORDS:
                best[i] = best[j] + [letters[j:i]]
                break
    return best[n] if n else None


def header_words(line: str) -> list[str] | None:
    """Allowlist words of a header line, or None if the line is not an allowlist header."""
    s = line.strip()
    if not _LETTERS_RE.fullmatch(s):
        return None
    return _segment(re.sub(r"[^a-z]", "", s.lower()))


def _denylist_tokens() -> list[str] | None:
    """Lowercased denylist tokens (corpus + local file, as the scanner loads them) plus
    protected names; None if the denylist cannot be loaded (callers fail closed)."""
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("_diag_redaction",
                                                      SCRIPTS / "check_doc_redaction.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        tokens = [t for _, t in mod._load_denylist(mod._load_corpus())]
    except Exception:  # noqa: BLE001 - fail closed
        return None
    try:
        from ledger_agent.core import privacy

        for item in privacy.get_protected_names():
            for part in (item if isinstance(item, (tuple, list)) else (item,)):
                tokens.extend(w for w in re.findall(r"[a-z]+", str(part).lower()) if w)
    except Exception:  # noqa: BLE001 - protected names are best-effort extra
        pass
    return tokens


def withheld_words() -> frozenset[str] | None:
    """Allowlist words that a denylist token matches (substring, either direction)."""
    with _silenced():
        tokens = _denylist_tokens()
    if tokens is None:
        return None
    return frozenset(w for w in HEADER_WORDS
                     if any(t and (t in w or w in t) for t in tokens))


def _read_pdf(path: Path) -> tuple[list[str], int]:
    """Extract lines exactly as the parser does; also return the page count."""
    import pdfplumber

    from ledger_agent.core.parsers.bank_x4_checking import _extract_lines_by_y

    with pdfplumber.open(str(path)) as pdf:
        pages = len(pdf.pages)
    return _extract_lines_by_y(path), pages


def _load_find_breaks():
    import importlib.util

    spec = importlib.util.spec_from_file_location("_diag_tieout_report",
                                                  SCRIPTS / "tieout_report.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.find_breaks


def _statements(db_path: Path, year: int, parser_id: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT account_id, statement_period, source_file FROM imported_statements"
            " WHERE parser_id=? AND statement_period LIKE ? ORDER BY statement_period,"
            " account_id", (parser_id, f"{year}-%")).fetchall()]
    finally:
        conn.close()


def _section_spans(lines: list[str], patterns) -> set[int]:
    """Indexes of lines the parser's own section slicing hands to its row regexes."""
    from ledger_agent.core.parsers.bank_x4_checking import _slice_section

    idx: set[int] = set()
    for start, end in patterns:
        sec = _slice_section(lines, start, end)
        if not sec:
            continue
        # _slice_section returns lines by value; locate them after the start line.
        in_sec = False
        for i, ln in enumerate(lines):
            if not in_sec and re.search(start, ln, re.IGNORECASE):
                in_sec = True
                continue
            if in_sec:
                if re.search(end, ln, re.IGNORECASE):
                    break
                idx.add(i)
    return idx


_SECTION_PATTERNS = (
    (r"^Other Withdrawals\s*$", r"^Total Other Withdrawals"),
    (r"^Other Deposits\s*$", r"^Total Other Deposits"),
    (r"^Customer Deposits\s*$", r"^Total Customer Deposits"),
    (r"^Card Withdrawals\s*$", r"^Total Card Withdrawals"),
)


_TOKEN_RE = re.compile(
    r"(?P<lead>[-(])?[ ]*(?P<dollar>\$)?(?P<gap>[ ]*)(?P<amt>\d[\d,]*\.\d{2})(?P<trail>[-)])?"
    r"|(?P<num>\d+)"
    r"|(?P<word>[A-Za-z]+)"
    r"|(?P<lone>\$)"
    r"|(?P<punct>[^\sA-Za-z0-9])"
)
_MAX_SHAPE_TOKENS = 14


def line_shape(line: str, date_re, split: bool = False) -> str:
    """Token-class shape of a line (classes only, never text): DATE AMT AMT_NEG NUM WORDS
    PUNCT, plus a leading SPLIT when the previous section line was a transaction."""
    toks: list[str] = []
    pos = 0
    m = date_re.match(line)
    if m and m.end() > 0:
        toks.append("DATE")
        pos = m.end()
    for t in _TOKEN_RE.finditer(line, pos):
        g = t.lastgroup
        if t.group("amt"):
            lead, trail = t.group("lead"), t.group("trail")
            if lead == "(" or trail == ")":
                toks.append("NEG_PAREN")
            elif lead == "-":
                toks.append("NEG_LEAD")
            if t.group("dollar"):
                toks.append("AMT_DOLLAR" if not t.group("gap") else "DOLLAR")
                if t.group("gap"):
                    toks.append("AMT_BARE")
            else:
                toks.append("AMT_BARE")
            if trail == "-":
                toks.append("NEG_TRAIL")
            continue
        cls = {"num": "NUM", "word": "WORDS", "lone": "DOLLAR", "punct": "PUNCT"}[g]
        if cls in ("WORDS", "PUNCT") and toks and toks[-1] == cls:
            continue
        toks.append(cls)
    if len(toks) > _MAX_SHAPE_TOKENS:
        toks = toks[:_MAX_SHAPE_TOKENS] + ["MORE"]
    return " ".join((["SPLIT"] if split else []) + toks)


def is_total_line(line: str) -> bool:
    """True when every letter run segments into allowlisted words and includes 'total'."""
    letters = re.sub(r"[^a-z]", "", line.lower())
    words = _segment(letters) if letters else None
    return bool(words) and "total" in words


_GROUPING_RE = re.compile(r"\d{1,3}(,\d{3})*\.\d{2}")


def _amount_context(m, line: str) -> tuple[str, bool]:
    """Class of the character just before the amount the parser took, and whether the
    amount has valid thousands grouping (classes / booleans only)."""
    for i in range(m.re.groups, 0, -1):
        g = m.group(i)
        if g and re.fullmatch(r"[\d,]+\.\d{2}", g):
            start = m.start(i)
            if start == 0:
                return "start", bool(_GROUPING_RE.fullmatch(g))
            c = line[start - 1]
            cls = ("digit" if c.isdigit() else "letter" if c.isalpha()
                   else "space" if c.isspace() else "punct")
            return cls, bool(_GROUPING_RE.fullmatch(g))
    return "start", False


def _section_detail(p, lines, year, period, patterns, tx_re, dep_re, date_re) -> list[dict]:
    """Per parser section (withdrawals, other deposits, customer deposits): parsed sum,
    Total line amount (None if absent), and the parsed lines' shape/amount info."""
    from ledger_agent.core.parsers.bank_x4_checking import _slice_section

    fns = (lambda: p._parse_section(lines, year, period, is_debit=True),
           lambda: p._parse_section(lines, year, period, is_debit=False),
           lambda: p._parse_customer_deposits(lines, year, period),
           lambda: p._parse_section(lines, year, period, is_debit=True, card=True))
    out: list[dict] = []
    for n, ((start, end), fn) in enumerate(zip(patterns, fns)):
        d: dict = {"got": None, "total": None, "parsed": []}
        try:
            d["got"] = sum((abs(t.amount) for t in fn()), Decimal("0"))
            sec = _slice_section(lines, start, end)
            join = getattr(p, "_join_wrapped", None)
            if join and n != 2:
                sec = join(sec)
            rx = dep_re if n == 2 else tx_re
            for ln in sec:
                m = rx.match(ln)
                if m:
                    amts = [Decimal(x.replace(",", "")) for x in _AMOUNT_RE.findall(ln)]
                    prev, ok = _amount_context(m, ln)
                    d["parsed"].append((line_shape(ln, date_re), len(amts),
                                        abs(amts[-1]) if amts else Decimal("0"), prev, ok))
        except Exception:  # noqa: BLE001 - booleans only
            d["got"] = None
        for ln in lines:
            if re.search(end, ln, re.IGNORECASE):
                found = _AMOUNT_RE.findall(ln)
                if found:
                    d["total"] = Decimal(found[-1].replace(",", ""))
                break
        out.append(d)
    return out


def _diff_info(d: dict, gap, tol, line_amts, unparsed_sum) -> dict:
    """Booleans / header indexes explaining a section whose parsed sum != Total line."""
    diff = d["got"] - d["total"] if d["got"] is not None and d["total"] is not None else None
    if diff is None:
        return {"sign": "none", "gap": False, "one": False, "two": False,
                "line_at": "none", "sum_at": "none"}
    mag = abs(diff)
    amts = [row[2] for row in d["parsed"]]
    two = any(abs(amts[i] + amts[j] - mag) <= tol
              for i in range(len(amts)) for j in range(i + 1, len(amts)))
    at = sorted({h for h, vals in line_amts if any(abs(v - mag) <= tol for v in vals)})
    sum_at = sorted(h for h, v in unparsed_sum.items() if abs(v - mag) <= tol)
    return {
        "sign": "plus" if diff > 0 else "minus",
        "gap": gap is not None and abs(gap - mag) <= tol,
        "one": any(abs(x - mag) <= tol for x in amts),
        "two": two,
        "line_at": ",".join(str(h) for h in at) or "none",
        "sum_at": ",".join(str(h) for h in sum_at) or "none",
    }


def _analyse(parser_cls, lines: list[str], period: str,
             withheld: frozenset[str] | None = frozenset()) -> dict:
    p = parser_cls()
    year = int(period[:4]) if _PERIOD_RE.fullmatch(period) else 0
    tx_re, dep_re = parser_cls._TX_RE, parser_cls._CUST_DEP_RE
    date_re = re.compile(tx_re.pattern.split("(.*?)")[0], re.IGNORECASE)

    txns = (p._parse_section(lines, year, period, is_debit=False)
            + p._parse_customer_deposits(lines, year, period)
            + p._parse_section(lines, year, period, is_debit=True)
            + p._parse_section(lines, year, period, is_debit=True, card=True))
    parsed = len(txns)
    reparse_tie = False
    try:
        beg, end = p._extract_balances("\n".join(lines))
        if beg is not None and end is not None:
            reparse_tie = abs(beg + sum((t.amount for t in txns), type(beg)(0)) - end
                              ) <= type(beg)("0.01")
    except Exception:  # noqa: BLE001 - bool only
        reparse_tie = False
    in_sections = _section_spans(lines, _SECTION_PATTERNS)

    wrap = getattr(parser_cls, "_wrap_continues", None)

    def consumed(i: int, ln: str) -> bool:
        if i not in in_sections:
            return False
        if tx_re.match(ln) or dep_re.match(ln):
            return True
        return bool(wrap and i > 0 and i - 1 in in_sections and wrap(lines[i - 1], ln))

    unparsed = [bool(_AMOUNT_RE.search(ln)) and not consumed(i, ln)
                for i, ln in enumerate(lines)]
    starts = [re.compile(s, re.IGNORECASE) for s, _ in _SECTION_PATTERNS]
    ends = [re.compile(e, re.IGNORECASE) for _, e in _SECTION_PATTERNS]
    headers: list[tuple[str, str, int]] = []  # (words, parser match, unparsed count)
    before_first = 0
    header_at = [bool(header_words(ln)) for ln in lines]

    def hdr_count(i: int) -> int:
        return sum(header_at[:i])

    shapes: list[tuple[int, str, bool, str, bool]] = []  # idx, shape, total, eq, prevdated
    zero = Decimal("0")
    tol = Decimal("0.01")
    beg = end_bal = None
    try:
        beg, end_bal = p._extract_balances("\n".join(lines))
    except Exception:  # noqa: BLE001
        pass
    dep_sum = sum((t.amount for t in txns if t.amount > 0), zero)
    wd_sum = sum((-t.amount for t in txns if t.amount < 0), zero)
    gap = (abs(beg + dep_sum - wd_sum - end_bal)
           if beg is not None and end_bal is not None else None)
    details = _section_detail(p, lines, year, period, _SECTION_PATTERNS, tx_re, dep_re,
                              date_re)
    sec_totals = [d["total"] for d in details if d["total"] is not None]
    sec_match = [d["got"] is not None and d["total"] is not None
                 and abs(d["got"] - d["total"]) <= tol for d in details]
    sec_diffs = [abs(d["got"] - d["total"]) for d, m in zip(details, sec_match)
                 if not m and d["got"] is not None and d["total"] is not None
                 and abs(d["got"] - d["total"]) >= tol]
    targets = [(tag, val) for tag, val in (("opening", beg), ("closing", end_bal),
                                           ("gap", gap), ("dep_sum", dep_sum),
                                           ("wd_sum", wd_sum))
               if val is not None and val >= tol]
    line_amts: list[tuple[int, list[Decimal]]] = []
    unparsed_sum: dict[int, Decimal] = {}
    for i, ln in enumerate(lines):
        if header_words(ln):
            continue
        vals = [Decimal(x.replace(",", "")) for x in _AMOUNT_RE.findall(ln)]
        if vals:
            line_amts.append((hdr_count(i), vals))
            if unparsed[i] and not is_total_line(ln):
                unparsed_sum[hdr_count(i)] = unparsed_sum.get(hdr_count(i), zero) + sum(
                    vals, zero)
    for i, ln in enumerate(lines):
        words = header_words(ln)
        if not words and unparsed[i]:
            prev_tx = i > 0 and i - 1 in in_sections and bool(tx_re.match(lines[i - 1]))
            amts = [Decimal(a.replace(",", "")) for a in _AMOUNT_RE.findall(ln)]
            eq = "none"
            for tag, val in targets:
                if val is not None and any(abs(a - val) <= tol for a in amts):
                    eq = tag
                    break
            else:
                if any(abs(a - t) <= tol for a in amts for t in sec_diffs):
                    eq = "sec_diff"
                elif any(abs(a - t) <= tol for a in amts for t in sec_totals if t >= tol):
                    eq = "sec_total"
            prev_dated = (i > 0 and bool(date_re.match(lines[i - 1]))
                          and not _AMOUNT_RE.search(lines[i - 1]))
            shapes.append((len(headers), line_shape(ln, date_re, prev_tx),
                           is_total_line(ln), eq, prev_dated))
        if words:
            kind = ("start" if any(r.search(ln) for r in starts)
                    else "end" if any(r.search(ln) for r in ends) else "none")
            shown = ("[withheld]" if withheld is None else
                     " ".join("[withheld]" if w in withheld else w for w in words))
            headers.append((shown, kind, 0))
        elif unparsed[i]:
            if headers:
                w, k, c = headers[-1]
                headers[-1] = (w, k, c + 1)
            else:
                before_first += 1
    return {
        "lines": len(lines),
        "date_lines": sum(1 for ln in lines if date_re.match(ln)),
        "parsed": parsed,
        "reparse_tie": reparse_tie,
        "unparsed": sum(unparsed),
        "before_first": before_first,
        "headers": headers,
        "shapes": shapes,
        "section_match": sec_match,
        "section_diff": [(_diff_info(d, gap, tol, line_amts, unparsed_sum), d["parsed"])
                         if not m else None for d, m in zip(details, sec_match)],
    }


def _masked_account(db_path: Path, account_id: str) -> str:
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT account_number_masked FROM accounts WHERE id=?",
                           (account_id,)).fetchone()
        return str(row[0]) if row and row[0] else ""
    finally:
        conn.close()


def diagnose(db_path: Path, year: int, parser_id: str,
             pdf_roots: tuple[Path, ...] = ()) -> list[str]:
    """Structure-only lines for every statement of ``parser_id`` in ``year``."""
    try:
        with _silenced():
            import ledger_agent.core.parsers  # noqa: F401  (registers parsers)
            from ledger_agent.core.parsers.registry import ParserRegistry

            parser_cls = ParserRegistry.get(parser_id)
            if parser_cls is None or not hasattr(parser_cls, "_TX_RE"):
                return [f"FY{int(year)} tieout-diag: unsupported parser"]
            breaks, _counts = _load_find_breaks()(Path(db_path), year)
            broken = {(b["account_id"], b["period"]) for b in breaks}
            stmts = _statements(Path(db_path), year, parser_id)
    except Exception as exc:  # noqa: BLE001 - type only
        return [f"FY{int(year)} tieout-diag: unavailable ({type(exc).__name__})"]

    withheld = withheld_words()
    out = [f"FY{int(year)} tieout-diag: statements={len(stmts)} "
           f"breaks={sum(1 for a, p, _ in stmts if (a, p) in broken)}",
           f"header_words_withheld={len(HEADER_WORDS) if withheld is None else len(withheld)}"]
    for n, (acct, period, src) in enumerate(stmts, 1):
        tag = f"stmt={n} period={period if _PERIOD_RE.fullmatch(period) else '?'}"
        tie = (acct, period) not in broken
        try:
            exists = bool(src) and Path(src).is_file()
        except OSError:
            exists = False
        found, moved = (Path(src) if exists else None), False
        if not exists:
            try:
                with _silenced():
                    from ledger_agent.core import statement_locator

                    found = statement_locator.find_statement(
                        parser_cls, period, _masked_account(db_path, acct), src, pdf_roots)
            except Exception:  # noqa: BLE001 - type only is never needed here
                found = None
            moved = found is not None
        out.append(f"{tag} tie={tie} exists={exists or moved}"
                   + (" located=moved" if moved else ""))
        if found is None:
            continue
        try:
            with _silenced():
                lines, pages = _read_pdf(found)
                info = _analyse(parser_cls, lines, period, withheld)
        except Exception as exc:  # noqa: BLE001 - type only
            out.append(f"{tag} unreadable ({type(exc).__name__})")
            continue
        out.append(f"{tag} pages={int(pages)} lines={info['lines']} "
                   f"date_lines={info['date_lines']} parsed={info['parsed']} "
                   f"unparsed_amount_lines={info['unparsed']}")
        out.append(f"{tag} reparse_tie={info['reparse_tie']}")
        out.append(f"{tag} unparsed_before_first_header={info['before_first']}")
        for h, (words, kind, cnt) in enumerate(info["headers"], 1):
            out.append(f"{tag} header={words} parser_pattern={kind} "
                       f"unparsed_amount_lines={cnt}")
        for sidx, ok in enumerate(info["section_match"], 1):
            out.append(f"{tag} section_index={sidx} section_total_match={ok}")
        for sidx, item in enumerate(info["section_diff"], 1):
            if item is None:
                continue
            di, parsed_lines = item
            out.append(f"{tag} section_index={sidx} section_diff_sign={di['sign']} "
                       f"diff_eq_gap={di['gap']} diff_eq_one_parsed={di['one']} "
                       f"diff_eq_two_parsed={di['two']} diff_eq_line_at={di['line_at']} "
                       f"diff_eq_sum_unparsed_at={di['sum_at']}")
            for shape, ntok, _amt, prev, gok in parsed_lines:
                out.append(f"{tag} section_index={sidx} parsed_shape={shape} "
                           f"amt_tokens={ntok} amt_prev={prev} amt_grouping_ok={gok}")
        for hidx, shape, total, eq, prevd in info["shapes"]:
            out.append(f"{tag} header_index={hidx} shape={shape} total={total} eq={eq} "
                       f"prev_dated_no_amount={prevd}")
    return out


if __name__ == "__main__":
    print("run via: scripts/goal_check.py --tieout-diag YEAR")
