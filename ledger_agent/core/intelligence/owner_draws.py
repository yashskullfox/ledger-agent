"""
intelligence/owner_draws.py  –  Owner draws to the owners' own accounts (C-04 / D2)
─────────────────────────────────────────────────────────────────────────────────────
Owner decision D2: partners are not on payroll. Money moved out of a business
account to an owner's *own* account is an owner draw / distribution (COA 3040),
not an internal transfer (9000) and not payroll.

The owners' accounts are identified by their last 4 digits, kept only in the
gitignored ``private/institutions.py``::

    OWNER_DRAW_ACCOUNTS = {"last4": [...]}

This module is the single shared matcher used by the brokerage parsers and the
classifier:

* :func:`account_refs` finds 4-digit groups that are *immediately* preceded by
  an account marker (``x1234``, ``*1234``, ``...1234``, ``acct 1234``,
  ``account ending 1234``, ``ending in 1234``, ``ACCT# 1234``). Dates, amounts,
  check numbers and the tail of a longer digit run never match.
* :func:`apply_owner_draw_rule` recodes a matching outflow to 3040 (not a
  transfer), or tags an outgoing transfer to an unlisted, non-entity account
  with ``owner_draw_candidate`` (coding unchanged) for the self-audit.

C-29 / D15: money that comes in from a listed owner account is a capital contribution
(COA 3010). Brokerage account numbers of the shape ``99-999999-9`` are also recognised;
their "last 4" are the last 4 digits of the whole number, suffix included.

The matched digits are never logged or echoed.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

from ledger_agent.core.models import Transaction, TransactionType
from ledger_agent.core.privacy import ACCOUNT_REF_RE, BROKERAGE_ACCOUNT_RE

OWNER_DRAW_CODE = "3040"
OWNER_DRAW_NAME = "Members Distributions / Owner Draws"
OWNER_CONTRIBUTION_CODE = "3010"
OWNER_CONTRIBUTION_NAME = "Members Capital Contributions"
OWNER_DRAW_CANDIDATE_TAG = "owner_draw_candidate"
TRANSFER_CODE = "9000"


def _load_listed_last4() -> frozenset[str]:
    """Read ``OWNER_DRAW_ACCOUNTS["last4"]`` from the private config.

    A missing ``private/institutions.py``, a missing ``OWNER_DRAW_ACCOUNTS`` name
    (``from x import y`` raises ImportError for both) or a malformed value all
    yield an empty set, so nothing is reclassified.
    """
    try:
        from private.institutions import OWNER_DRAW_ACCOUNTS as _CFG  # type: ignore
    except ImportError:
        return frozenset()
    try:
        values = _CFG.get("last4") or []
        return frozenset(
            s for s in (str(v).strip() for v in values) if len(s) == 4 and s.isdigit()
        )
    except (AttributeError, TypeError):
        return frozenset()


# Last-4 digits of the owners' own accounts. Module-level so tests can monkeypatch it.
OWNER_DRAW_LAST4: frozenset[str] = _load_listed_last4()

PARTNER_TAG_PREFIX = "partner:"


def _load_partner_map() -> dict[str, str]:
    """Read optional ``OWNER_DRAW_ACCOUNTS["partner_by_last4"]`` (C-17).

    Maps an owner account's last 4 digits to a partner id. Missing or malformed
    (anything but a dict of 4-digit str -> non-empty str) yields no attribution.
    """
    try:
        from private.institutions import OWNER_DRAW_ACCOUNTS as _CFG  # type: ignore
    except ImportError:
        return {}
    try:
        raw = _CFG.get("partner_by_last4") or {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, str] = {}
        for k, v in raw.items():
            k2, v2 = str(k).strip(), str(v).strip().lower()
            if len(k2) == 4 and k2.isdigit() and v2:
                out[k2] = v2
        return out
    except (AttributeError, TypeError):
        return {}


# Owner account last-4 -> partner id. Module-level so tests can monkeypatch it.
PARTNER_BY_LAST4: dict[str, str] = _load_partner_map()


def partner_tag(txn: Transaction) -> str | None:
    """The partner id carried by a ``partner:<id>`` tag on ``txn``, if any."""
    for t in txn.tags or []:
        if isinstance(t, str) and t.startswith(PARTNER_TAG_PREFIX):
            pid = t[len(PARTNER_TAG_PREFIX):].strip().lower()
            if pid:
                return pid
    return None

# A 4-digit group immediately preceded by an account marker, case-insensitive.
# The grammar lives in core/privacy.py (ACCOUNT_MARKER_PATTERN / ACCOUNT_REF_RE)
# so this matcher and the egress firewall (P-05) agree on what an account
# reference is:
#   x1234 / XXXX1234 / XXXX-1234   (x not part of a word or number)
#   *1234 / **1234 / ** 1234   (any run of stars)
#   ...1234 / …1234
#   acct 1234 / ACCT# 1234 / acct no. 1234 / account 1234 / account ending (in) 1234
#   ending in 1234
# The group must not be followed by another digit (or "-digit"), so the last 4
# digits of a longer run, dates (01/15, 2026-01-14) and amounts never match.
_ACCOUNT_REF_RE = ACCOUNT_REF_RE


def account_refs(text: str) -> list[str]:
    """Last 4 digits of every account reference in ``text``.

    Marker-preceded 4-digit groups and full brokerage numbers (``99-999999-9``).
    """
    if not text:
        return []
    refs = [m.group(1) for m in _ACCOUNT_REF_RE.finditer(text)]
    return refs + [_last4(m.group(0)) for m in BROKERAGE_ACCOUNT_RE.finditer(text)]


def _own_refs(text: str, own: frozenset[str]) -> set[str]:
    """References in ``text`` that name one of the entity's ``own`` accounts.

    Statements print the same brokerage account with or without its suffix, so a
    full number is the entity's own when either form ends in a known last-4.
    """
    hits = {r for r in account_refs(text) if r in own}
    hits |= {_last4(m.group(0)) for m in BROKERAGE_ACCOUNT_RE.finditer(text)
             if _last4(m.group(1)) in own}
    return hits


def _last4(masked: str) -> str:
    digits = re.sub(r"\D", "", masked or "")
    return digits[-4:] if len(digits) >= 4 else ""


def known_account_last4(account_id: str | None = None) -> frozenset[str]:
    """Last-4 of the entity's own accounts, best effort.

    With ``account_id`` (a stored account) → the accounts of that account's entity.
    Without it (parse time, entity unknown) → every account in the DB. Returns an
    empty set when the DB does not exist yet (never creates it) or cannot be read.
    """
    try:
        from ledger_agent.core.database import AccountRepo, EntityRepo, _resolve_db_path

        if not _resolve_db_path(None).exists():
            return frozenset()
        if account_id:
            acct = AccountRepo.get_by_id(account_id)
            entity_ids = [acct.entity_id] if acct else []
        else:
            entity_ids = [e.id for e in EntityRepo.list_all()]
        out = set()
        for eid in entity_ids:
            for a in AccountRepo.list_for_entity(eid):
                tail = _last4(a.account_number_masked)
                if tail:
                    out.add(tail)
        return frozenset(out)
    except Exception:  # best effort: a missing/old schema must never break parsing
        return frozenset()


def _match_text(txn: Transaction, context: str = "") -> str:
    return " ".join(p for p in (txn.description, txn.raw_description, context) if p)


def is_listed_owner_draw(txn: Transaction, context: str = "") -> bool:
    """True when ``txn`` is an outflow referencing a listed owner account."""
    if not OWNER_DRAW_LAST4 or txn.amount >= 0:
        return False
    return any(r in OWNER_DRAW_LAST4 for r in account_refs(_match_text(txn, context)))


# Cash movements only: a dividend, trade or interest row is never a contribution.
_CASH_IN_TYPES = (TransactionType.TRANSFER_IN, TransactionType.CREDIT)


def is_listed_owner_contribution(txn: Transaction, context: str = "") -> bool:
    """True when ``txn`` is a cash inflow from a listed owner account (C-29 / D15)."""
    if (not OWNER_DRAW_LAST4 or txn.amount <= 0
            or txn.transaction_type not in _CASH_IN_TYPES):
        return False
    return any(r in OWNER_DRAW_LAST4 for r in account_refs(_match_text(txn, context)))


def _attribute_partner(txn: Transaction, refs: list[str]) -> None:
    partners = {PARTNER_BY_LAST4[r] for r in refs if r in PARTNER_BY_LAST4}
    if len(partners) == 1 and partner_tag(txn) is None:  # ambiguous -> unattributed
        txn.tags = [*txn.tags, PARTNER_TAG_PREFIX + next(iter(partners))]


def _is_transfer_like(txn: Transaction) -> bool:
    return (
        txn.is_transfer
        or txn.coa_code == TRANSFER_CODE
        or txn.transaction_type == TransactionType.TRANSFER_OUT
    )


def apply_owner_draw_rule(
    txn: Transaction,
    *,
    own_last4: Iterable[str] | None = None,
    context: str = "",
) -> str | None:
    """Apply the D2 owner-draw rule to one transaction, in place.

    Returns ``"draw"`` (recoded to 3040, not a transfer), ``"contribution"`` (inflow
    from a listed account, recoded to 3010, not a transfer), ``"candidate"`` (outgoing
    transfer to an unlisted account outside the entity; coding unchanged, tagged
    ``owner_draw_candidate``) or ``None`` (untouched).

    ``context`` is extra statement text (e.g. a wrapped continuation line) searched
    for account references. ``own_last4`` is the entity's own accounts; when None
    it is looked up lazily from the DB (only if a candidate needs ruling out).
    """
    text = _match_text(txn, context)
    if is_listed_owner_contribution(txn, context):
        txn.coa_code = OWNER_CONTRIBUTION_CODE
        txn.coa_name = OWNER_CONTRIBUTION_NAME
        txn.is_transfer = False
        txn.transaction_type = TransactionType.CREDIT
        _attribute_partner(txn, account_refs(text))
        return "contribution"
    if txn.amount >= 0:
        return None
    refs = account_refs(text)
    if not refs:
        return None
    if any(r in OWNER_DRAW_LAST4 for r in refs):
        txn.coa_code = OWNER_DRAW_CODE
        txn.coa_name = OWNER_DRAW_NAME
        txn.is_transfer = False
        if txn.transaction_type == TransactionType.TRANSFER_OUT:
            txn.transaction_type = TransactionType.DEBIT
        if OWNER_DRAW_CANDIDATE_TAG in txn.tags:
            txn.tags = [t for t in txn.tags if t != OWNER_DRAW_CANDIDATE_TAG]
        _attribute_partner(txn, refs)
        return "draw"
    if not _is_transfer_like(txn):
        return None
    own = (
        frozenset(own_last4)
        if own_last4 is not None
        else known_account_last4(txn.account_id or None)
    )
    if set(refs) <= _own_refs(text, own):
        return None  # transfer between the entity's own accounts
    if OWNER_DRAW_CANDIDATE_TAG not in txn.tags:
        txn.tags = [*txn.tags, OWNER_DRAW_CANDIDATE_TAG]
    return "candidate"
