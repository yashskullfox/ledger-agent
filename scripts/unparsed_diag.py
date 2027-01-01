"""R-19 unparsed-PDF diagnostic, structure only (OWNER-RUN via goal_check --diag unparsed).

For every PDF under the roots that no registered parser claims, reports counts, booleans,
parser ids, allowlisted header words and a guessed YYYY-MM statement period.  No file name,
path, raw line, amount, account digit or detection token is ever printed; exceptions print
the type only.  Detection tokens are only the ones each parser module already loaded; they
are matched in memory and reduced to counts.  The database is not opened.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
SCRIPTS = Path(__file__).resolve().parent

# Parsers whose can_parse compares with spaces removed from both sides.
_SPACELESS = frozenset(("bank_x_checking", "bank_x2_checking", "bank_x3_checking"))
_MAX_HEADERS = 25
_TOP_MONTHS = 4
_HINT_WORDS = ("statement monthly quarterly annual year end tax form consolidated confirmation "
               "trade summary realized dividends interest supplemental corrected").split()
_TAX_FORM_RE = re.compile(r"(?<![\d,.$])(?:1099|1065|1042)(?![\d,.])")

# The non-token checks of each parser's can_parse: (name, "any" or "none", literals).
_LAYOUT_CONDS = {
    "bank_x4_checking": (
        ("checking_phrase", "any", ("CHECKING", "BUSINESS ESSENTIALS")),
        ("no_card_phrase", "none", ("TRIPLE CASH", "CENTRAL BILL", "CARDMEMBER")),
    ),
    "bank_x4_creditcard": (
        ("no_checking_phrase", "none", ("CHECKING",)),
        ("card_phrase", "any", ("TRIPLE CASH", "CREDIT CARD", "CENTRAL BILL", "CARDMEMBER")),
    ),
    "broker_z": (
        ("title_phrase", "any", ("ACTIVITY STATEMENT", "ACCOUNT STATEMENT")),
    ),
}

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_WORD_DATE = (r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d{1,2}"
              r"\s*,?\s*\d{4}")
_NUM_DATE = r"\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})"
_ISO_DATE = r"\d{4}-\d{2}-\d{2}"
_DATE = f"(?:{_WORD_DATE}|{_NUM_DATE}|{_ISO_DATE})"
_SEP = r"\s*(?:-|–|—|to|through|thru)\s*"
# Ordered: explicit statement-period phrases first, then a bare date range.  Group 1 is
# the date that closes the period.
_PERIOD_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    rf"period[^0-9\n]{{0,20}}?{_DATE}{_SEP}({_DATE})",
    rf"(?:closing\s*date|statement\s*date|ending\s*balance\s*on|period\s*ending)[:\s]*({_DATE})",
    rf"\bfor\s+({_NUM_DATE})",
    rf"{_DATE}{_SEP}({_DATE})",
))
_MONTH_STATEMENT_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{4})\s+statement",
    re.IGNORECASE)
_AS_OF_RE = re.compile(rf"\bas\s*of[:\s]*({_DATE})", re.IGNORECASE)
_ANY_DATE_RE = re.compile(rf"(?<!\d)({_DATE})(?!\d)", re.IGNORECASE)
_MASK_RE = re.compile(
    r"(?:\*{2,}|x{3,}|•{2,}|ending\s*in|account\s*(?:number|no\.?|#)\s*:?)[\s*x•-]*\d{3,}",
    re.IGNORECASE)


@contextlib.contextmanager
def _silenced():
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        yield


def _load_tieout_diag():
    spec = importlib.util.spec_from_file_location("_unparsed_tieout_diag",
                                                  SCRIPTS / "tieout_diag.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _extract(path: Path) -> tuple[str, int, str]:
    """The text the importer hands to can_parse, the page count, the first two pages."""
    import pdfplumber

    from ledger_agent.core.parsers.base import BaseStatementParser

    with pdfplumber.open(str(path)) as pdf:
        pages = len(pdf.pages)
        first = "\n".join(page.extract_text(x_tolerance=3, y_tolerance=3) or ""
                          for page in pdf.pages[:2])
    return BaseStatementParser.extract_text(path), pages, first


def _parsers() -> dict[str, type]:
    import ledger_agent.core.parsers  # noqa: F401  (registers parsers)
    from ledger_agent.core.parsers.registry import ParserRegistry

    return {pid: ParserRegistry.get(pid) for pid in sorted(ParserRegistry.list_parsers())}


def _claimed(parsers: dict[str, type], text: str) -> bool:
    for cls in parsers.values():
        try:
            if cls.can_parse(text):
                return True
        except Exception:  # noqa: BLE001 - a crashing detector claims nothing
            continue
    return False


def _squash(value: str) -> str:
    return "".join(value.split()).upper()


def _token_checks(pid: str, cls: type, text: str) -> list[tuple[bool, bool]]:
    """Per detection token: (found as the parser compares, found ignoring whitespace)."""
    cfg = getattr(sys.modules.get(cls.__module__), "_CFG", None) or {}
    upper, squashed = text.upper(), _squash(text)
    spaceless = upper.replace(" ", "")
    return [(str(t).replace(" ", "") in spaceless if pid in _SPACELESS else t in upper,
             _squash(str(t)) in squashed) for t in (cfg.get("detect") or [])]


def _token_hits(pid: str, cls: type, text: str) -> tuple[int, int, int]:
    """(hits as the parser compares, hits ignoring all whitespace, token total)."""
    checks = _token_checks(pid, cls, text)
    return sum(h for h, _ in checks), sum(n for _, n in checks), len(checks)


def _conditions(pid: str, cls: type, text: str) -> list[tuple[str, bool, bool]]:
    """Every can_parse condition as (name, ok, ok ignoring whitespace)."""
    out = [(f"token_{i}", bool(h), bool(n))
           for i, (h, n) in enumerate(_token_checks(pid, cls, text), 1)]
    upper, squashed = text.upper(), _squash(text)
    for name, mode, literals in _LAYOUT_CONDS.get(pid, ()):
        plain = any(lit in upper for lit in literals)
        loose = any(_squash(lit) in squashed for lit in literals)
        want = mode == "any"
        out.append((name, plain == want, loose == want))
    return out


def _top_months(counts: Counter, limit: int | None = _TOP_MONTHS) -> str:
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit or 12]
    return ",".join(f"{ym}:{n}" for ym, n in ranked) or "none"


def period_candidates(text: str) -> Counter:
    """Months named by a period, date-range or as-of phrase; each date counts once."""
    spots: dict[int, str] = {}
    for pattern in (*_PERIOD_PATTERNS, _AS_OF_RE):
        for m in pattern.finditer(text):
            found = _ym(m.group(1))
            if found:
                spots[m.start(1)] = found
    counts = Counter(spots.values())
    for m in _MONTH_STATEMENT_RE.finditer(text):
        year, month = int(m.group(2)), _MONTHS.index(m.group(1).lower()) + 1
        if 1990 <= year <= 2099:
            counts[f"{year}-{month:02d}"] += 1
    return counts


def date_months(text: str) -> Counter:
    return Counter(ym for ym in (_ym(m.group(1)) for m in _ANY_DATE_RE.finditer(text)) if ym)


def doc_hints(first_pages: str) -> str:
    words = set(re.findall(r"[a-z]+", first_pages.lower()))
    if _TAX_FORM_RE.search(first_pages):
        words.add("form")
    return ",".join(w for w in _HINT_WORDS if w in words) or "none"


def _ym(date_text: str) -> str | None:
    s = date_text.lower()
    if re.fullmatch(_ISO_DATE, s):
        year, month = int(s[:4]), int(s[5:7])
    elif re.fullmatch(_NUM_DATE, s):
        month, _day, year = (int(x) for x in s.split("/"))
        year += 2000 if year < 100 else 0
    else:
        month = _MONTHS.index(s[:3]) + 1
        year = int(s[-4:])
    return f"{year}-{month:02d}" if 1 <= month <= 12 and 1990 <= year <= 2099 else None


def period_guess(text: str) -> str:
    for pattern in _PERIOD_PATTERNS:
        for m in pattern.finditer(text):
            found = _ym(m.group(1))
            if found:
                return found
    for m in _MONTH_STATEMENT_RE.finditer(text):
        year, month = int(m.group(2)), _MONTHS.index(m.group(1).lower()) + 1
        if 1990 <= year <= 2099:
            return f"{year}-{month:02d}"
    return "none"


def _header_lines(tie, text: str, withheld) -> list[str]:
    seen: dict[str, None] = {}
    for line in text.splitlines():
        words = tie.header_words(line)
        if words:
            shown = ("[withheld]" if withheld is None else
                     " ".join("[withheld]" if w in withheld else w for w in words))
            seen.setdefault(shown[:150], None)
    return list(seen)


def _pdfs(pdf_roots: tuple) -> list[Path]:
    found: dict[Path, None] = {}
    for root in pdf_roots:
        for pdf in sorted(Path(root).expanduser().rglob("*.pdf")):
            found.setdefault(pdf.resolve(), None)
    return list(found)


def diagnose(db_path: Path, fiscal_year: int, pdf_roots: tuple = ()) -> list[str]:
    """Structure-only lines for every PDF under ``pdf_roots`` that no parser claims."""
    head = f"FY{int(fiscal_year)} unparsed-diag:"
    if not pdf_roots:
        return [f"{head} no pdf roots (pass --pdf-root DIR)"]
    try:
        with _silenced():
            parsers = _parsers()
            tie = _load_tieout_diag()
            pdfs = _pdfs(pdf_roots)
        withheld = tie.withheld_words()
    except Exception as exc:  # noqa: BLE001 - type only
        return [f"{head} unavailable ({type(exc).__name__})"]

    body: list[str] = []
    index = claimed = 0
    for path in pdfs:
        try:
            with _silenced():
                text, pages, first = _extract(path)
                if _claimed(parsers, text):
                    claimed += 1
                    continue
                hits = {pid: _token_hits(pid, cls, text) for pid, cls in parsers.items()}
                headers = _header_lines(tie, text, withheld)
                guess = period_guess(text)
                conds = {pid: _conditions(pid, cls, text) for pid, cls in parsers.items()
                         if any(hits[pid][:2])}
                candidates, months = period_candidates(text), date_months(text)
                hints = doc_hints(first)
        except Exception as exc:  # noqa: BLE001 - type only
            index += 1
            body.append(f"pdf={index} unreadable ({type(exc).__name__})")
            continue
        index += 1
        tag = f"pdf={index}"
        lines = [ln for ln in text.splitlines() if ln.strip()]
        body.append(f"{tag} pages={int(pages)} lines={len(lines)} text_extracted={bool(lines)} "
                    f"period_guess={guess} has_account_mask={bool(_MASK_RE.search(text))}")
        ranked = sorted(((max(h, n) / m, max(h, n), pid) for pid, (h, n, m) in hits.items()
                         if m and max(h, n)), key=lambda r: (-r[0], -r[1], r[2]))
        body.append(f"{tag} closest={ranked[0][2] if ranked else 'none'}")
        body.append(f"{tag} period_candidates={_top_months(candidates, None)}")
        body.append(f"{tag} date_months={_top_months(months)}")
        body.append(f"{tag} doc_hints={hints}")
        for pid, (h, n, m) in hits.items():
            body.append(f"{tag} parser={pid} token_hits={h} of {m} nospace_hits={n}")
        for pid, checks in conds.items():
            for name, ok, loose in checks:
                body.append(f"{tag} parser={pid} cond={name} ok={ok} nospace_ok={loose}")
        for words in headers[:_MAX_HEADERS]:
            body.append(f"{tag} header={words}")
        if len(headers) > _MAX_HEADERS:
            body.append(f"{tag} headers_not_shown={len(headers) - _MAX_HEADERS}")

    return [f"{head} pdfs={len(pdfs)} claimed={claimed} unclaimed={index}",
            f"{head} parsers={len(parsers)} header_words_withheld="
            f"{len(tie.HEADER_WORDS) if withheld is None else len(withheld)}"] + body


if __name__ == "__main__":
    print("run via: scripts/goal_check.py --diag unparsed YEAR --pdf-root DIR")
