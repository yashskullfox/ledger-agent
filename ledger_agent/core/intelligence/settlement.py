"""
intelligence/settlement.py  –  Coding of money movements that have no other side (C-30)
─────────────────────────────────────────────────────────────────────────────────────
A leg flagged as an internal transfer must have its opposite leg in another account of
the entity.  When none exists, the money crossed the entity's boundary.  The rules here
decide what it was, following the treatment in the owner's reference books (D16):

* a transfer under one dollar: a bank's account-verification deposit → other income;
* a Zelle payment to a named payee: a contractor / professional → 5071.

:func:`cash_wording_code` holds the wording rules for bank rows that never were transfers:
mobile (check) deposits are customer receipts, cash taken out is an owner draw, and a card
cash-reward redemption reduces expenses.

Pure and local: no DB, no network, nothing logged.  Each settled row carries a
``settled:<rule>`` tag, so a reviewer can find it; once a person has recoded a tagged row it
is never settled again.  When the other side arrives in a later import, the row becomes a
transfer again (``api._reopen_settled_legs``).
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import NamedTuple

from ledger_agent.core.models import Transaction

SETTLED_TAG_PREFIX = "settled:"
MICRO_DEPOSIT_LIMIT = Decimal("1")


class Settlement(NamedTuple):
    code: str
    name: str
    rule: str


# A payee, not one of the entity's own accounts ("ZELLE PAYMENT TO SAVINGS").
_ZELLE_PAYEE_RE = re.compile(
    r"(?<![^\W\d_])ZELLE\b.*?\bTO\s+"
    r"(?!(?:MY\s+|OWN\s+|OUR\s+)*(?:OWN|SELF|SAVINGS?|CHECKING|BROKERAGE|ACCOUNT|ACCT|CARD)\b)"
    r"[^\W\d_]{2,}")
# A fee about cash, or the undoing of a movement, is not the movement itself.
_NOT_THE_MOVEMENT_RE = re.compile(
    r"(?<![^\W\d_])(?:FEES?|(?:SUR)?CHARGES?|REVERS\w*|REFUND\w*|PAYMENTS?)(?![^\W\d_])")
# A broker's hold on a deposit and its release: bookkeeping inside one account.
_HOLD_RE = re.compile(r"^\s*(?:ADJUSTMENT|CANCELLATION)\b.*\bDEPOSIT")
_MOBILE_DEPOSIT_RE = re.compile(r"(?<![^\W\d_])MOBILE\s*(?:CHECK\s*)?DEPOSITS?(?![^\W\d_])")
_CASH_OUT_RE = re.compile(
    r"(?<![^\W\d_])(?:CUSTOMER|ATM|CASH|COUNTER|TELLER)\s*WITHDRAWALS?(?![^\W\d_])")
_CASH_REWARD_RE = re.compile(
    r"(?<![^\W\d_])CASH\s*(?:BACK|REWARDS?\s*(?:REDEMPTION|CREDIT|DEPOSIT))(?![^\W\d_])")


def is_deposit_hold(txn: Transaction) -> bool:
    """A broker's deposit hold or its cancellation; never one side of a transfer."""
    return bool(_HOLD_RE.search((txn.description or "").upper()))


def settled_rule(tags: list[str] | None) -> str | None:
    """The rule named by a ``settled:<rule>`` tag, if any."""
    for tag in tags or []:
        if isinstance(tag, str) and tag.startswith(SETTLED_TAG_PREFIX):
            return tag[len(SETTLED_TAG_PREFIX):]
    return None


def settle_unpaired_leg(txn: Transaction) -> Settlement | None:
    """What an internal-transfer leg without any partner really was, or None."""
    if txn.amount and abs(txn.amount) < MICRO_DEPOSIT_LIMIT:
        if txn.amount > 0:
            return Settlement("4030", "Other Income", "micro_deposit")
        return Settlement("5020", "Bank & Transaction Fees", "micro_deposit")
    if txn.amount < 0 and _ZELLE_PAYEE_RE.search((txn.description or "").upper()):
        return Settlement("5071", "Legal & Professional Fees", "zelle_payee")
    return None


def cash_wording_code(description: str, amount: float | Decimal) -> Settlement | None:
    """Category given by unambiguous cash wording, or None."""
    up = (description or "").upper()
    if _NOT_THE_MOVEMENT_RE.search(up):
        return None
    if amount > 0 and _CASH_REWARD_RE.search(up):
        return Settlement("5080", "Other Operating Expenses", "cash_reward")
    if amount > 0 and _MOBILE_DEPOSIT_RE.search(up):
        return Settlement("4020", "Service Revenue", "mobile_deposit")
    if amount < 0 and _CASH_OUT_RE.search(up):
        return Settlement("3040", "Members Distributions / Owner Draws", "cash_withdrawal")
    return None
