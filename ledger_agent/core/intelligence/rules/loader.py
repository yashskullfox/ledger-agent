"""Per-locale keyword rule loader (M-01).

Rule files are JSON inside this package (``rules/<locale>.json``) so they ship in the wheel
and load through ``importlib.resources`` on any OS.  A rule is
``{"pattern": regex, "code", "name", "transfer"}``; ``{LB}`` / ``{LA}`` expand to the
letter-boundary lookarounds used by the local backend.  Patterns are matched against the
description both NFKC+casefolded and additionally accent-folded, so author non-English
keywords accent-free (``NOMINA`` matches "nómina" and "nomina").

``FI_CLASSIFIER_LOCALES`` (comma list) restricts the loaded locales; default is all shipped.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from importlib import resources

_NOT_LETTER_BEFORE = r"(?<![^\W\d_])"
_NOT_LETTER_AFTER = r"(?![^\W\d_])"
_PKG = "ledger_agent.core.intelligence.rules"
_cache: dict[tuple[str, ...], list[tuple[re.Pattern[str], str, str, bool]]] = {}


def normalize(text: str) -> str:
    """NFKC + casefold."""
    return unicodedata.normalize("NFKC", text or "").casefold()


def fold_accents(text: str) -> str:
    """NFKC + casefold, then NFKD with combining marks dropped."""
    decomposed = unicodedata.normalize("NFKD", normalize(text))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def shipped_locales() -> list[str]:
    names = [p.name[:-5] for p in resources.files(_PKG).iterdir() if p.name.endswith(".json")]
    return sorted(names, key=lambda n: (n != "en", n))  # English first: it wins ties


def active_locales() -> list[str]:
    shipped = shipped_locales()
    raw = os.environ.get("FI_CLASSIFIER_LOCALES", "").strip()
    if not raw:
        return shipped
    wanted = [x.strip().lower() for x in raw.split(",") if x.strip()]
    return [loc for loc in shipped if loc in wanted]


def _expand(pattern: str) -> str:
    return pattern.replace("{LB}", _NOT_LETTER_BEFORE).replace("{LA}", _NOT_LETTER_AFTER)


def _load(locale: str) -> list[tuple[re.Pattern[str], str, str, bool]]:
    text = resources.files(_PKG).joinpath(f"{locale}.json").read_text(encoding="utf-8")
    out = []
    for r in json.loads(text)["rules"]:
        out.append((re.compile(_expand(r["pattern"]), re.IGNORECASE), r["code"], r["name"], bool(r["transfer"])))
    return out


def load_rules() -> list[tuple[re.Pattern[str], str, str, bool]]:
    """Compiled (pattern, code, name, is_transfer) for the active locales, in order."""
    key = tuple(active_locales())
    if key not in _cache:
        rules: list[tuple[re.Pattern[str], str, str, bool]] = []
        for loc in key:
            rules.extend(_load(loc))
        _cache[key] = rules
    return _cache[key]


def raw_rules() -> list[tuple[str, str, str, bool]]:
    """Uncompiled (pattern, code, name, is_transfer) across ALL shipped locales."""
    out = []
    for loc in shipped_locales():
        text = resources.files(_PKG).joinpath(f"{loc}.json").read_text(encoding="utf-8")
        out.extend((_expand(r["pattern"]), r["code"], r["name"], bool(r["transfer"]))
                   for r in json.loads(text)["rules"])
    return out


def keyword_pattern(keyword: str) -> re.Pattern[str]:
    """C-09: letter-boundary, case-insensitive pattern for one literal keyword.

    Used for the private ``intra_xfer_keywords``: "ACME" no longer matches "ACMEDIA", while
    glued reference digits or symbols ("ACME1234", "ACME*PAY") still match.  Whitespace in
    the keyword matches any whitespace run.
    """
    body = r"\s+".join(re.escape(w) for w in keyword.split())
    return re.compile(f"{_NOT_LETTER_BEFORE}(?:{body}){_NOT_LETTER_AFTER}", re.IGNORECASE)


def matches_keyword(description: str, keywords: list[str] | tuple[str, ...]) -> bool:
    """True if any non-blank keyword appears in *description* as a whole word / phrase."""
    return any(keyword_pattern(k).search(description or "") for k in keywords if k and k.strip())


# ── M-07: locale-driven tax-payment cues (D3 routing) ──────────────────────────
class _TaxCues:
    def __init__(self, data: dict) -> None:
        def comp(pats: list[str]) -> list[re.Pattern[str]]:
            return [re.compile(_expand(p), re.IGNORECASE) for p in pats]

        self.fold = bool(data.get("fold_accents", False))
        self.ptet = comp(data["ptet"])
        self.payroll = comp(data["payroll"])
        self.estimated = comp(data["estimated"])
        self.marker = comp(data["federal_marker"])
        self.tax_word = re.compile(_expand(data["tax_word"]), re.IGNORECASE)


_tax_cache: dict[tuple[str, ...], list[_TaxCues]] = {}


def _tax_cues() -> list[_TaxCues]:
    key = tuple(active_locales())
    if key not in _tax_cache:
        cues = []
        for loc in key:
            text = resources.files(_PKG).joinpath(f"{loc}.json").read_text(encoding="utf-8")
            data = json.loads(text).get("tax_cues")
            if data:
                cues.append(_TaxCues(data))
        _tax_cache[key] = cues
    return _tax_cache[key]


def route_tax_payment(description: str | None):
    """Route an OUTGOING tax payment by memo cues from the active locales (D3).

    Uses the decision table in ``accounting.withholding.route_from_cues`` (PTET -> 5045,
    payroll + federal marker -> 5040, estimated -> 3040, bare federal marker or both
    cues -> 9999), with the cue regexes taken from ``rules/<locale>.json``.  Returns ``TaxPaymentRoute``
    or None.
    """
    from ledger_agent.core.accounting import withholding as w

    raw = description or ""
    folded = fold_accents(raw)
    # Cues are pooled across the active locales, so a line mixing English and Spanish
    # wording ("IRS ... NOMINA") is judged on all of its cues, not on the first locale's.
    def hit(attr: str) -> bool:
        return any(
            p.search(folded if c.fold else raw) for c in _tax_cues() for p in getattr(c, attr)
        )

    # One decision table (withholding.route_from_cues); only the cue data is per locale.
    return w.route_from_cues(
        ptet=hit("ptet"),
        payroll=hit("payroll"),
        estimated=hit("estimated"),
        marker=hit("marker"),
        tax_word=any(c.tax_word.search(folded if c.fold else raw) for c in _tax_cues()),
    )
