"""
core/statement_period.py  –  Which months does one statement cover?  (C-36)
───────────────────────────────────────────────────────────────────────────
Brokers often send one statement for two or three quiet months ("February 1, 2026 -
March 31, 2026").  A statement is filed under its last month; this finds the first one.

Only whole months count: the range must begin on the 1st and end at a month's end, so a card
cycle (Jan 15 - Feb 14) stays a one-month statement.  When the text also holds a range for
the last month alone, the longer one is a year-to-date column, and the statement is monthly.

Pure: text in, "YYYY-MM" out.
"""
from __future__ import annotations

import calendar
import re
from datetime import date

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS |= {name.lower(): i for i, name in enumerate(calendar.month_abbr) if name}
_MONTHS["sept"] = 9
_NAME = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE = (rf"(?:(?:{_NAME})\.?\s*\d{{1,2}}(?:\s*,?\s*\d{{4}})?"
         r"|\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{4}-\d{2}-\d{2})")
_RANGE_RE = re.compile(
    rf"(?<![A-Za-z0-9/])({_DATE})\s*(?:-|–|—|to|through)\s*({_DATE})(?![0-9/])", re.IGNORECASE)
_LONGEST = 12


def _parse(text: str, year: int | None) -> date | None:
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text)
        if "/" in text:
            parts = [int(p) for p in text.split("/")]
            y = parts[2] if len(parts) == 3 else year
            return date(y + 2000 if y < 100 else y, parts[0], parts[1]) if y else None
        m = re.match(r"([A-Za-z]+)\.?\s*(\d{1,2})(?:\s*,?\s*(\d{4}))?$", text)
        y = int(m.group(3)) if m and m.group(3) else year
        return date(y, _MONTHS[m.group(1).lower()], int(m.group(2))) if m and y else None
    except (ValueError, KeyError):
        return None


def first_month(text: str, period: str) -> str:
    """First month covered by the statement filed under *period*; *period* when monthly."""
    best: str | None = None
    for m in _RANGE_RE.finditer(text or ""):
        end = _parse(m.group(2), int(period[:4]) if period[:4].isdigit() else None)
        if end is None or f"{end:%Y-%m}" != period:
            continue
        start = _parse(m.group(1), end.year)
        if start is None or start > end:
            continue
        if f"{start:%Y-%m}" == period:
            return period  # the last month on its own: a monthly statement
        whole = start.day == 1 and end.day == calendar.monthrange(end.year, end.month)[1]
        months = (end.year - start.year) * 12 + end.month - start.month + 1
        if whole and months <= _LONGEST:
            best = max(best or "", f"{start:%Y-%m}")
    return best or period


def months_between(first: str, last: str) -> list[str]:
    """Every "YYYY-MM" from *first* to *last*, inclusive."""
    y, m = int(first[:4]), int(first[5:7])
    out: list[str] = []
    while (p := f"{y}-{m:02d}") <= last:
        out.append(p)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out
