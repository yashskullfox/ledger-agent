"""
parsers/base.py  –  Abstract base class for all statement parsers
─────────────────────────────────────────────────────────────────
To add a new institution:
  1. Subclass BaseStatementParser
  2. Implement `can_parse()` and `parse()`
  3. Decorate with @ParserRegistry.register
"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ledger_agent.core.models import ParsedStatement


class BaseStatementParser(ABC):
    """All statement parsers must implement this interface."""

    PARSER_ID: str = ""  # unique slug, e.g. "bank_x_checking"
    INSTITUTION: str = ""  # human-readable, e.g. "Bank X"

    @classmethod
    @abstractmethod
    def can_parse(cls, text: str) -> bool:
        """Return True if `text` (full PDF text) belongs to this parser."""

    @abstractmethod
    def parse(self, pdf_path: Path) -> ParsedStatement:
        """Parse the PDF and return a fully-populated ParsedStatement."""

    @staticmethod
    def extract_text(pdf_path: Path) -> str:
        """Concatenate all pages of a PDF into one string."""
        try:
            import pdfplumber
        except ImportError:
            raise ImportError(
                "pdfplumber is required to parse PDF files. "
                "Install it with: pip install pdfplumber"
            )
        pages: list[str] = []
        with pdfplumber.open(str(pdf_path)) as pdf:
            for page in pdf.pages:
                t = page.extract_text(x_tolerance=3, y_tolerance=3)
                if t:
                    pages.append(t)
        return "\n".join(pages)

    @staticmethod
    def parse_amount(raw: str) -> Decimal | None:
        """
        Convert a raw string amount such as "~$X,XXX" or "(XXX.XX)" to Decimal.
        Parentheses denote negative values (accounting convention).
        """
        if not raw:
            return None
        raw = raw.strip()
        negative = raw.startswith("(") or raw.startswith("-")
        cleaned = re.sub(r"[()$, ]", "", raw)
        try:
            value = Decimal(cleaned)
            return -abs(value) if negative else abs(value)
        except InvalidOperation:
            return None

    @staticmethod
    def parse_date(raw: str, year: int | None = None) -> date | None:
        """
        Parse common date formats: MM/DD, MM/DD/YYYY, MM/DD/YY, YYYY-MM-DD.
        If only MM/DD is supplied, `year` is used as the year.
        """
        if not raw:
            return None
        raw = raw.strip()
        for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                continue

        target_year = year if year is not None else 2000
        if target_year < 100:
            target_year += 2000
        try:
            return datetime.strptime(f"{raw}/{target_year}", "%m/%d/%Y").date()
        except ValueError:
            return None

    @staticmethod
    def period_from_date(d: date) -> str:
        """Return 'YYYY-MM' for a date."""
        return d.strftime("%Y-%m")

    @staticmethod
    def mask_account(full_number: str) -> str:
        """Return last 4 digits of an account number."""
        cleaned = re.sub(r"\D", "", full_number)
        return cleaned[-4:] if len(cleaned) >= 4 else cleaned


# ---------------------------------------------------------------------------
# C-18: canonical instrument naming
# ---------------------------------------------------------------------------
# Option ticker format (one form everywhere: Position.symbol/name, realised-trade
# symbol and tag, wash-sale key):
#
#     "<UNDERLYING> <YYMMDD> <C|P> <STRIKE>"      e.g. "ABC 260717 C 38", "ABC 260717 P 37.5"
#
# STRIKE has no trailing zeros. Inputs understood: broker Z "ABC 17JUL26 38 C",
# OCC compact "ABC260717C00038000", and broker Y text "CALL ABC 07/17/26 38".
# Anything else (stocks, unknown text) is returned unchanged (stripped, so stock
# tickers are never altered).
_MONTHS = {m: i for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), start=1)}
_OPT_Z_RE = re.compile(
    r"^([A-Z][A-Z0-9_.]{0,11})\s+(\d{1,2})([A-Z]{3})(\d{2})\s+(\d+(?:\.\d+)?)\s+([CP])$")
_OPT_OCC_RE = re.compile(r"^([A-Z][A-Z0-9.]{0,5})\s*(\d{6})([CP])(\d{8})$")
_OPT_TEXT_RE = re.compile(
    r"\b(CALL|PUT)\s+([A-Z][A-Z0-9.]{0,5})\s+(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\s+\$?(\d+(?:\.\d+)?)")
_OPT_NORM_RE = re.compile(r"^[A-Z][A-Z0-9_.]{0,11} \d{6} [CP] \d+(?:\.\d+)?$")


def _fmt_strike(raw: str) -> str:
    d = Decimal(raw)
    s = format(d.normalize(), "f")
    return s


def normalize_instrument(raw: str | None) -> str:
    """Return the canonical option ticker for an option contract, else ``raw`` stripped."""
    if raw is None:
        return ""
    s = " ".join(raw.strip().split())
    u = s.upper()
    try:
        if _OPT_NORM_RE.match(u):
            return u
        m = _OPT_Z_RE.match(u)
        if m and m.group(3) in _MONTHS:
            und, dd, mon, yy, strike, cp = m.groups()
            return f"{und} {yy}{_MONTHS[mon]:02d}{int(dd):02d} {cp} {_fmt_strike(strike)}"
        m = _OPT_OCC_RE.match(u)
        if m:
            und, ymd, cp, k = m.groups()
            return f"{und} {ymd} {cp} {_fmt_strike(str(Decimal(k) / 1000))}"
        m = _OPT_TEXT_RE.search(u)
        if m:
            kind, und, mo, dd, yy, strike = m.groups()
            return (f"{und} {yy[-2:]}{int(mo):02d}{int(dd):02d} {kind[0]} "
                    f"{_fmt_strike(strike)}")
    except (InvalidOperation, ValueError):
        # Best effort: an option description that does not parse keeps its stripped text.
        pass
    return s


def is_option_instrument(raw: str | None) -> bool:
    return bool(_OPT_NORM_RE.match(normalize_instrument(raw)))
