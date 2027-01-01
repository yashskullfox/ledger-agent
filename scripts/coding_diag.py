"""C-23 coding diagnostic: tax and suspense rows by keyword family (OWNER-RUN via
``goal_check --diag coding YEAR``).

Families are the core's own: the per-locale keyword rules (grouped by COA name), the D3
tax cues and the withholding keywords.  A row counts once in every family it matches, and once in every pair of them.
Lines carry only family names, COA codes and row counts.  The database is opened
read-only (SQLite ``mode=ro``); only ``description``, ``coa_code`` and ``is_transfer``
are read.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from importlib import resources
from itertools import combinations
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from ledger_agent.core.accounting import withholding  # noqa: E402
from ledger_agent.core.intelligence.rules import loader  # noqa: E402

_SUSPENSE_CODES = ("9999", "5999")
_TRANSFER_CODE = "9000"
# D3 cue family -> (attribute on the loader's cues, English regex in withholding)
_CUES = (
    ("cue_ptet", "ptet", withholding._PTET_RE),
    ("cue_payroll", "payroll", withholding._PAYROLL_CUE_RE),
    ("cue_estimated", "estimated", withholding._ESTIMATED_CUE_RE),
    ("cue_federal_marker", "marker", withholding._FEDERAL_MARKER_RE),
)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _rule_names() -> dict[str, str]:
    """COA code -> family slug, from the shipped rule files (first locale wins)."""
    names: dict[str, str] = {}
    for loc in loader.shipped_locales():
        path = resources.files(loader._PKG).joinpath(f"{loc}.json")
        for rule in json.loads(path.read_text(encoding="utf-8"))["rules"]:
            names.setdefault(rule["code"], _slug(rule["name"]))
    return names


def families(description: str, rule_names: dict[str, str] | None = None) -> list[str]:
    """Sorted family names the description matches (possibly empty)."""
    names = rule_names if rule_names is not None else _rule_names()
    raw = description or ""
    norm, folded = loader.normalize(raw), loader.fold_accents(raw)
    found = {
        names[code]
        for pattern, code, _name, _xfer in loader.load_rules()
        if pattern.search(norm) or pattern.search(folded)
    }
    cues = loader._tax_cues()
    for family, attr, english in _CUES:
        if english.search(raw) or any(
            p.search(folded if c.fold else raw) for c in cues for p in getattr(c, attr)
        ):
            found.add(family)
    if any(c.tax_word.search(folded if c.fold else raw) for c in cues):
        found.add("cue_tax_word")
    if withholding.matches_withholding_keyword(raw):
        found.add("withholding_keyword")
    return sorted(found)


def _safe_code(code: str | None) -> str:
    text = str(code or "")
    if not text:
        return "empty"
    return text if re.fullmatch(r"\d{4}", text) else "other"


def diagnose(db_path, fiscal_year: int, pdf_roots=()) -> list[str]:
    """Count FY rows per keyword family and stored code; suspense/review rows separately."""
    fy = int(fiscal_year)
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute(
            "SELECT description, coa_code, is_transfer FROM transactions "
            "WHERE statement_period LIKE ?",
            (f"{fy}-%",),
        ).fetchall()

    names = _rule_names()
    by_family: Counter = Counter()
    by_pair: Counter = Counter()
    suspense: Counter = Counter()
    suspense_rows = 0
    for description, code, is_transfer in rows:
        matched = families(description, names)
        safe = _safe_code(code)
        by_family.update((family, safe) for family in matched)
        by_pair.update((a, b, safe) for a, b in combinations(matched, 2))
        if safe in _SUSPENSE_CODES or (safe == _TRANSFER_CODE and not is_transfer):
            suspense_rows += 1
            suspense.update((safe, family) for family in (matched or ["none"]))

    prefix = f"FY{fy} coding-diag:"
    return (
        [f"{prefix} rows={len(rows)} suspense_rows={suspense_rows}"]
        + [f"{prefix} family={f} code={c} rows={n}" for (f, c), n in sorted(by_family.items())]
        + [f"{prefix} pair={a}__{b} code={c} rows={n}"
           for (a, b, c), n in sorted(by_pair.items())]
        + [f"{prefix} suspense code={c} family={f} rows={n}"
           for (c, f), n in sorted(suspense.items())]
    )
