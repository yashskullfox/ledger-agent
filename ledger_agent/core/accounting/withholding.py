"""
accounting/withholding.py  –  Partner withholding reclassification (ARCH-29)
─────────────────────────────────────────────────────────────────────────────
For pass-through entities (LLCs taxed as partnerships), estimated tax
payments made from the entity's bank account are partner draws, NOT
entity-level tax expenses (the entity pays no federal/state corporate tax).

This module audits the transaction table for any transactions with
coa_code in the ``WITHHOLDING_EXPENSE_CODES`` set (e.g. 5050) that match
the ``WITHHOLDING_KEYWORDS`` pattern, and reclassifies them to 3040
(Members Distributions / Owner Draws).

Usage::

    from ledger_agent.core.accounting.withholding import reclassify_partner_withholding
    count = reclassify_partner_withholding(entity_id="...")
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

# COA codes that INCORRECTLY classify pass-through tax payments as expenses
WITHHOLDING_EXPENSE_CODES: frozenset = frozenset({"5050", "5055"})

# Target COA code for pass-through entity tax payments
WITHHOLDING_TARGET_CODE = "3040"  # Members Distributions / Owner Draws

# Keywords in transaction description that identify tax payments
WITHHOLDING_KEYWORDS: tuple = (
    "usataxpymt",
    "irs",
    "estimated tax",
    "owner draw",
    "distribution",
    "member draw",
)

# C-01: keywords match whole words only ("irs" must not match "first", "affairs"
# or "chairs").  Letter boundaries rather than ``\b`` so reference digits glued
# onto a keyword ("IRS2024") still match; multi-word keywords allow any
# whitespace between words; a plural "s"/"es" is accepted ("distributions",
# "owner draws", "estimated taxes"), as the old substring match did.
_WITHHOLDING_RE = re.compile(
    r"(?<![^\W\d_])(?:"
    + "|".join(r"\s+".join(re.escape(w) for w in kw.split()) for kw in WITHHOLDING_KEYWORDS)
    + r")(?:e?s)?(?![^\W\d_])",
    re.IGNORECASE,
)


# ── C-05 / D3: federal & state tax-payment routing ─────────────────────────────
# (a) EFTPS 941/940 payroll-tax deposits are entity expenses (5040); partners'
#     own 1040-ES estimates paid from the business account are draws (3040).
# (b) Elected state PTET payments are entity-level deductible taxes (5045).
# Anything federal that carries neither cue is ambiguous -> suspense 9999.
PAYROLL_TAX_CODE, PAYROLL_TAX_NAME = "5040", "Payroll Tax Expense"
PTET_CODE, PTET_NAME = "5045", "Taxes & Licenses — State PTET"
PTET_TAG = "ptet_payment"  # Q-03 links these rows to pte_payments
AMBIGUOUS_TAX_TAG = "tax_payment_ambiguous"  # self-audit counts these
SUSPENSE_CODE = "9999"

_PTET_RE = re.compile(
    r"(?<![^\W\d_])(?:MO[\s\-]?PTE|PTET|PTE\s+TAX(?:ES)?)(?![^\W\d_])"
    r"|(?<![^\W\d_])PTE(?![^\W\d_]).*(?:DEPT\s*OF\s*REV|STATE|\bDOR\b)"
    r"|(?:DEPT\s*OF\s*REV|STATE|\bDOR\b).*(?<![^\W\d_])PTE(?![^\W\d_])",
    re.IGNORECASE,
)
_PAYROLL_CUE_RE = re.compile(
    r"(?<!\d)94[0-5](?!\d)|(?<![^\W\d_])PAYROLL(?![^\W\d_])", re.IGNORECASE
)
_ESTIMATED_CUE_RE = re.compile(
    r"1040[\s\-]?ES|(?<![^\W\d_])EST\.?\s+TAX|(?<![^\W\d_])ESTIMATED(?![^\W\d_])",
    re.IGNORECASE,
)
_FEDERAL_MARKER_RE = re.compile(
    r"USATAXPYMT|EFTPS|(?<![^\W\d_])IRS(?![^\W\d_])|FEDERAL\s+TAX|QUARTERLY\s+TAX",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TaxPaymentRoute:
    code: str
    name: str
    tag: str | None = None


def classify_tax_payment(description: str | None) -> TaxPaymentRoute | None:
    """Route an OUTGOING tax payment by its memo, or None when it is not one.

    PTET wording -> 5045 (tag ``ptet_payment``); 941/940/943/944/945 or payroll
    wording -> 5040; 1040-ES / "estimated" wording -> 3040; a federal marker
    (USATAXPYMT, EFTPS, IRS, ...) with neither cue, or with both -> 9999 tagged
    ``tax_payment_ambiguous``.
    """
    desc = description or ""
    return route_from_cues(
        ptet=bool(_PTET_RE.search(desc)),
        payroll=bool(_PAYROLL_CUE_RE.search(desc)),
        estimated=bool(_ESTIMATED_CUE_RE.search(desc)),
        marker=bool(_FEDERAL_MARKER_RE.search(desc)),
        tax_word=bool(re.search(r"\bTAX", desc, re.IGNORECASE)),
    )


def route_from_cues(
    *, ptet: bool, payroll: bool, estimated: bool, marker: bool, tax_word: bool
) -> TaxPaymentRoute | None:
    """The D3 decision table, in one place.  Callers say which cue families matched:
    :func:`classify_tax_payment` (English cues above) and
    ``intelligence.rules.loader.route_tax_payment`` (cues from ``rules/<locale>.json``).
    """
    if ptet:
        return TaxPaymentRoute(PTET_CODE, PTET_NAME, PTET_TAG)
    if payroll and not estimated and marker:
        return TaxPaymentRoute(PAYROLL_TAX_CODE, PAYROLL_TAX_NAME)
    if estimated and not payroll and (marker or tax_word):
        return TaxPaymentRoute(WITHHOLDING_TARGET_CODE, "Members Distributions / Owner Draws")
    if marker:
        return TaxPaymentRoute(SUSPENSE_CODE, "Unclassified", AMBIGUOUS_TAX_TAG)
    return None


def matches_withholding_keyword(description: str | None) -> bool:
    """True if *description* contains a WITHHOLDING_KEYWORDS entry as whole word(s)."""
    return bool(_WITHHOLDING_RE.search(description or ""))


def find_misclassified_withholding(
    entity_id: str,
    fiscal_year: int,
) -> list[str]:
    """
    Return transaction IDs that are incorrectly coded as entity-level tax
    expense when they should be partner draws (3040).

    A transaction qualifies if:
    - Its coa_code is in WITHHOLDING_EXPENSE_CODES
    - Its description contains at least one WITHHOLDING_KEYWORD as whole word(s)
      (case-insensitive; see ``matches_withholding_keyword``)
    - Its account belongs to entity_id

    Returns a list of transaction IDs.
    """
    from ledger_agent.core.database import AccountRepo, get_conn

    accounts = AccountRepo.list_for_entity(entity_id)
    if not accounts:
        return []
    account_ids = [a.id for a in accounts]
    placeholders = ",".join("?" * len(account_ids))

    prefix = f"{fiscal_year}-%"
    candidates: list[str] = []

    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, description, coa_code FROM transactions "
            f"WHERE account_id IN ({placeholders}) "
            f"  AND coa_code IN ({','.join('?' * len(WITHHOLDING_EXPENSE_CODES))}) "
            f"  AND statement_period LIKE ?",
            (*account_ids, *WITHHOLDING_EXPENSE_CODES, prefix),
        ).fetchall()

    for txn_id, desc, _code in rows:
        # C-05: entity-level PTET (5045) and payroll-tax deposits (5040) are not draws.
        if _PTET_RE.search(desc or "") or _PAYROLL_CUE_RE.search(desc or ""):
            continue
        if matches_withholding_keyword(desc):
            candidates.append(txn_id)

    return candidates


def reclassify_partner_withholding(
    entity_id: str,
    fiscal_year: int,
    *,
    dry_run: bool = False,
) -> int:
    """
    Reclassify pass-through tax-payment transactions from expense codes to
    3040 (Members Distributions).

    Args:
        entity_id: The entity whose transactions to audit.
        fiscal_year: The year to audit.
        dry_run: If True, return the count without writing changes.

    Returns:
        Number of transactions reclassified (or that would be reclassified).
    """
    txn_ids = find_misclassified_withholding(entity_id, fiscal_year)
    if not txn_ids or dry_run:
        if txn_ids:
            log.info(
                "ARCH-29 dry_run: %d transaction(s) would be reclassified to %s",
                len(txn_ids), WITHHOLDING_TARGET_CODE,
            )
        return len(txn_ids)

    from ledger_agent.core.database import get_conn

    with get_conn() as conn:
        conn.executemany(
            "UPDATE transactions SET coa_code = ? WHERE id = ?",
            [(WITHHOLDING_TARGET_CODE, tid) for tid in txn_ids],
        )

    log.info(
        "ARCH-29: reclassified %d transaction(s) → %s (Members Distributions)",
        len(txn_ids), WITHHOLDING_TARGET_CODE,
    )
    return len(txn_ids)
