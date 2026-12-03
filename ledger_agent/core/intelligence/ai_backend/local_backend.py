"""
intelligence/ai_backend/local_backend.py  –  Local rules-based AI backend
───────────────────────────────────────────────────────────────────────────
No API key required.  Uses:
  1. Keyword rules (ordered from most- to least-specific)
  2. rapidfuzz WRatio fuzzy matching against known vendor names
  3. Amount-sign heuristics for fallback classification

Rules match whole words only, and are sign-aware: revenue rules fire on
inflows only, and an inflow that matches an expense rule is a refund (same
expense code, contra-expense netting) — see ``_rule_result`` (C-01).
  4. Usage tracking for self-learning (records how often each rule fires)

Self-learning:
  When a user confirms a classification interactively, the backend:
  - Increments the rule's confirmed_count
  - Writes the updated memory file locally; it is derived from real
    transactions and must never be committed.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from ledger_agent.core.intelligence.ai_backend.base import AIBackend
from ledger_agent.core.intelligence.rules.loader import (
    fold_accents,
    keyword_pattern,
    load_rules,
    normalize,
    raw_rules,
    route_tax_payment,
)

_log = logging.getLogger(__name__)

# Intra-bank transfer keywords are institution-specific and live OUTSIDE source.
# Real keywords are loaded from private/institutions.py (gitignored). If the
# private module is absent, only the generic transfer rules below apply.
try:
    from private.institutions import BANK_X as _BANK_X_CFG  # type: ignore[import-not-found]
except ImportError:
    _BANK_X_CFG = {}
_INTRA_XFER_KEYWORDS: list[str] = _BANK_X_CFG.get("intra_xfer_keywords", [])

# Each tuple: (regex_pattern, coa_code, coa_name, is_transfer)
# Listed most-specific first.
#
# C-01 word boundaries: every vendor / keyword is wrapped in letter boundaries
# (``_w``) so "AWS" no longer matches "DRAWS", "UPS" no longer matches "GROUPS",
# "IRS" no longer matches "THEIRS" and "TAXI" no longer matches "TAXIDERMY".
# A *letter* boundary is used rather than ``\b`` because bank exports glue
# reference digits and symbols onto merchant names ("INTUIT35986178",
# "AMAZON.COM*AB12", "GOOGLE*FI"): ``\b`` treats digits as word characters and
# would reject "INTUIT35986178", while a digit or symbol next to the keyword is
# no evidence of a different word.  Where a keyword is deliberately a prefix of
# longer descriptors ("GOOGLE STO" for STORE/STORAGE, "INTUIT TRAN" for
# TRANSACTION) only the left boundary is applied.
#
# Sign (C-01): rules whose code is revenue (4xxx) only fire on inflows; expense
# rules (5xxx) on an inflow are reported as a refund (see classify_transaction).
_NOT_LETTER_BEFORE = r"(?<![^\W\d_])"
_NOT_LETTER_AFTER = r"(?![^\W\d_])"


def _w(alternatives: str) -> str:
    """Wrap a regex alternation in letter boundaries on both sides."""
    return f"{_NOT_LETTER_BEFORE}(?:{alternatives}){_NOT_LETTER_AFTER}"


def _lw(alternatives: str) -> str:
    """Left letter boundary only: the keyword may be a prefix of a longer word."""
    return f"{_NOT_LETTER_BEFORE}(?:{alternatives})"


# M-01: the keyword rules are data (core/intelligence/rules/<locale>.json), loaded per
# active locale.  Institution-specific intra-bank transfer keywords stay private and
# are matched first.
_INTRA_XFER_RULES = [
    (keyword_pattern(_kw), "9000", "Inter-Account Transfer", True)
    for _kw in _INTRA_XFER_KEYWORDS
    if _kw and _kw.strip()
]

# Uncompiled rules (all locales), read by core/privacy.py for its vendor vocabulary.
_RULES: list[tuple[str, str, str, bool]] = [
    *[(re.escape(_kw), "9000", "Inter-Account Transfer", True) for _kw in _INTRA_XFER_KEYWORDS],
    *raw_rules(),
]


def _active_rules() -> list[tuple[re.Pattern[str], str, str, bool]]:
    return [*_INTRA_XFER_RULES, *load_rules()]


# Letter runs of a description, for word-level fuzzy matching.
_WORD_RE = re.compile(r"[^\W\d_]+")

# Revenue rules that have an expense counterpart for outflows: a realised
# trading LOSS is 5070 (the brokerage parsers use the same pair).  Other
# revenue rules are skipped on outflows: a reinvestment debit buys shares,
# so it falls through to review instead.
_OUTFLOW_COUNTERPART: dict[str, tuple[str, str]] = {
    "4010": ("5070", "Realised Trading Losses"),
}

# Confidence for an INFLOW that matched an expense rule.  Lower than a debit
# match (0.90) because a credit from a vendor may also be a payout, but still
# above the default escalation threshold, so it is kept as a refund.
_REFUND_CONFIDENCE = 0.75


def _rule_result(
        code: str,
        name: str,
        xfer: bool,
        amount: float,
        confidence: float,
        reason: str,
) -> dict[str, Any]:
    """Build a classification result, treating expense codes on inflows as refunds.

    C-01 sign rule: an inflow that matches an expense vendor (5xxx) is a refund
    or reversal of that expense.  It keeps the expense code because the ledger's
    convention is contra-expense netting: generate_form_1065 does
    ``deductions -= amt`` (and ``cogs -= amt``), so a positive amount on the same
    code REDUCES the expense.  Coding it as revenue (4020) would overstate gross
    receipts, and Uncategorized (5999) would lose the vendor.
    """
    result: dict[str, Any] = {
        "coa_code": code,
        "coa_name": name,
        "is_transfer": xfer,
        "confidence": confidence,
        "reason": reason,
    }
    if amount > 0 and code.startswith("5"):
        result["refund"] = True
        result["confidence"] = min(confidence, _REFUND_CONFIDENCE)
        result["reason"] = f"{reason}; inflow → refund (reduces '{name}')"
    return result


_usage_counts: dict[str, int] = {}
_COMMIT_THRESHOLDS = {3, 10, 25}


class LocalBackend(AIBackend):
    """Rule-based backend with rapidfuzz fuzzy matching and usage tracking."""

    @property
    def backend_name(self) -> str:
        return "local"

    def classify_transaction(
            self,
            description: str,
            amount: float,
            context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        desc_up = description.upper()

        # 0. C-05 / D3: federal / PTET tax payments (outflows) route by memo cue.
        if amount < 0:
            tax = route_tax_payment(description)  # M-07: locale-driven cues
            if tax is not None:
                if tax.code == "9999":  # ambiguous: leave for review, never auto-book
                    return {
                        "coa_code": "9999",
                        "coa_name": "Unclassified – Review Required",
                        "is_transfer": False,
                        "confidence": 0.20,
                        "reason": "Federal tax payment without a payroll / 1040-ES cue",
                    }
                _usage_counts[tax.code] = _usage_counts.get(tax.code, 0) + 1
                return _rule_result(
                    tax.code, tax.name, False, amount, 0.90, f"Tax payment cue for '{tax.name}'"
                )

        # 1. Keyword rules (sign-aware, C-01)
        desc_norm = normalize(description)
        desc_fold = fold_accents(description)
        for pattern, code, name, xfer in _active_rules():
            if not (pattern.search(desc_norm) or pattern.search(desc_fold)):
                continue
            if amount < 0 and code.startswith("4"):
                counterpart = _OUTFLOW_COUNTERPART.get(code)
                if counterpart is None:
                    continue  # an outflow is never income: try the next rule
                code, name = counterpart
            _usage_counts[code] = _usage_counts.get(code, 0) + 1
            return _rule_result(code, name, xfer, amount, 0.90, f"Matched rule pattern for '{name}'")

        # 2. rapidfuzz fuzzy match against known vendor names
        try:
            from rapidfuzz import fuzz, process

            from ledger_agent.core.config import AUTO_CLASSIFY_THRESHOLD

            _vendors = {
                "INCFILE": ("5071", "Legal & Professional Fees", False),
                "QUICKBOOKS": ("5010", "Software & Subscriptions", False),
                "GOOGLE": ("5010", "Software & Subscriptions", False),
                "PAYROLL": ("5021", "Payroll & Wages", False),
                "AMAZON": ("5061", "Office & Shipping Supplies", False),
            }
            # C-01: compare whole words, not substrings. WRatio over the full
            # description scores a short vendor found INSIDE a word ("IRS" in
            # "FIRST", "KIRSCH") at 90; a per-word ratio still tolerates typos
            # ("QUIKBOOKS") but needs the word itself to resemble the vendor.
            best: tuple[str, float] | None = None
            for word in _WORD_RE.findall(desc_up):
                hit = process.extractOne(
                    word, list(_vendors.keys()),
                    scorer=fuzz.ratio,
                    score_cutoff=AUTO_CLASSIFY_THRESHOLD,
                )
                if hit and (best is None or hit[1] > best[1]):
                    best = (hit[0], hit[1])
            if best:
                vendor, score = best
                code, name, xfer = _vendors[vendor]
                return _rule_result(
                    code, name, xfer, amount, round(score / 100, 2),
                    f"Fuzzy match: '{vendor}' (score {score:.0f})",
                )
        except ImportError:
            pass

        # 3. Amount heuristic fallback
        if amount > 0:
            return {
                "coa_code": "4020",
                "coa_name": "Service Revenue",
                "is_transfer": False,
                "confidence": 0.30,
                "unmatched": True,
                "reason": "Positive amount → likely revenue (manual review needed)",
            }
        return {
            "coa_code": "5999",
            "coa_name": "Uncategorized Expense",
            "is_transfer": False,
            "confidence": 0.20,
            "unmatched": True,
            "reason": "No pattern matched – please classify manually",
        }

    def enhance_memory_rule(
            self,
            pattern: str,
            coa_code: str,
            confirmed_count: int,
    ) -> dict[str, Any]:
        # Generate simple variations: strip numbers, add wildcards
        cleaned = re.sub(r"\d+", "", pattern).strip()
        aliases = [cleaned] if cleaned != pattern else []
        if len(pattern) > 6:
            aliases.append(pattern[:6])
        return {
            "enhanced_pattern": cleaned or pattern,
            "suggested_aliases": aliases[:3],
            "confidence": min(0.5 + confirmed_count * 0.05, 0.95),
        }

    def explain_classification(
            self,
            description: str,
            coa_code: str,
            coa_name: str,
    ) -> str:
        return (
            f"Transaction '{description}' mapped to [{coa_code}] {coa_name} "
            f"via local rule-based matching."
        )

    def on_user_confirmed(
            self,
            description: str,
            coa_code: str,
            coa_name: str,
            is_transfer: bool,
    ) -> None:
        """Track confirmations and log a periodic progress note."""
        _usage_counts[coa_code] = _usage_counts.get(coa_code, 0) + 1
        count = _usage_counts[coa_code]
        if count in _COMMIT_THRESHOLDS:
            try:
                _log.info(
                    "Classification memory: %d transactions confirmed under '%s'. "
                    "Rules are saved locally in the data directory (gitignored; "
                    "never commit it -- it is derived from real transactions).",
                    count, coa_name,
                )
            except Exception:
                pass
