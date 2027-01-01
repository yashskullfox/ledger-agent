"""
intelligence/reconciler.py  –  Cross-account reconciliation
─────────────────────────────────────────────────────────────
Pairs the two legs of an internal transfer between two accounts of the
same entity (e.g. Broker Y → Bank X).

Algorithm (R-03):
  For each TRANSFER_OUT leg, look for a TRANSFER_IN leg that
    * sits in a DIFFERENT account (two legs in one account are not a transfer
      between the entity's accounts — usually a reversal or a refund),
    * has the same absolute amount, and
    * is dated within ±``MATCH_WINDOW_DAYS`` days (ACH / weekend settlement lag).
  The closest-dated candidate wins; ties keep input order.  Each leg is used once.

Entity scoping: ``Transaction`` carries no entity id, so callers must pass the
legs of ONE entity only (``api.reconcile_year`` and the CLI post-import reconcile
both read entity-scoped transactions — ARCH-30 / R-09).

``reconcile`` is a pure function: it neither mutates its input nor skips legs that
are already ``is_reconciled`` (re-running it gives the same pairs).  Callers that
want the result stored call ``TransactionRepo.mark_reconciled`` on the matched ids.
"""
from __future__ import annotations

from typing import NamedTuple

from ledger_agent.core.intelligence.settlement import is_deposit_hold, settle_unpaired_leg
from ledger_agent.core.models import Transaction, TransactionType

# Maximum settlement lag, in calendar days, between the two legs of a transfer.
# Seven days covers a weekend plus a holiday on a slow ACH.
MATCH_WINDOW_DAYS = 7


class ReconciliationMatch(NamedTuple):
    outgoing: Transaction  # TRANSFER_OUT leg
    incoming: Transaction  # TRANSFER_IN leg (a different account of the same entity)
    delta_days: int  # settlement lag (usually 0-2)


def reconcile(
        all_transactions: list[Transaction],
        tolerance_days: int = MATCH_WINDOW_DAYS,
) -> tuple[list[ReconciliationMatch], list[Transaction]]:
    """
    Match TRANSFER_OUT ↔ TRANSFER_IN pairs across different accounts.

    ``all_transactions`` must belong to a single entity.  Non-transfer rows are
    ignored.  The input objects are not modified.  Pairs are chosen for all legs
    together: closest dates first, then as many pairs as the legs allow.

    Returns:
        (matches, unmatched_transfers) — unmatched holds every TRANSFER_OUT /
        TRANSFER_IN leg that found no counterpart.
    """
    outgoing = [
        t for t in all_transactions if t.transaction_type == TransactionType.TRANSFER_OUT
    ]
    incoming = [
        t for t in all_transactions if t.transaction_type == TransactionType.TRANSFER_IN
    ]

    # C-30: every admissible (gap, out, in) pair; both legs in one account (or an
    # unknown account) is not an inter-account transfer, nor is a broker's deposit hold.
    # C-31: ties are broken by content, never by row id or input order, and a leg that has
    # another explanation (a payment to a payee) gives way to one that has none.
    def _rank(t: Transaction) -> tuple:
        return (settle_unpaired_leg(t) is not None, t.date, t.description or "",
                t.raw_description or "", t.account_id or "")

    out_rank = [_rank(t) for t in outgoing]
    in_rank = [_rank(t) for t in incoming]
    by_amount: dict = {}
    for i, inc in enumerate(incoming):
        if inc.account_id and not is_deposit_hold(inc):
            by_amount.setdefault(abs(inc.amount), []).append(i)
    options: dict[int, list[int]] = {}
    pairs = []
    for o, out in enumerate(outgoing):
        if not out.account_id or is_deposit_hold(out):
            continue
        near = sorted(
            (abs((incoming[i].date - out.date).days), in_rank[i], i)
            for i in by_amount.get(abs(out.amount), [])
            if incoming[i].account_id != out.account_id
            and abs((incoming[i].date - out.date).days) <= tolerance_days
        )
        options[o] = [i for _gap, _r, i in near]
        pairs += [(gap, out_rank[o][0] + r[0], out_rank[o], r, o, i) for gap, r, i in near]
    out_of: dict[int, int] = {}  # incoming index -> outgoing index
    taken: set[int] = set()
    # Closest dates first, over all legs, so a slow match never takes a same-day partner.
    for *_key, o, i in sorted(pairs):
        if o not in taken and i not in out_of:
            out_of[i] = o
            taken.add(o)

    def _place(start: int) -> bool:
        """Pair ``start``, moving already paired legs to other partners if needed."""
        came_from: dict[int, int] = {}  # incoming index -> outgoing index that reached it
        queue = [start]
        for o in queue:  # breadth first: the queue grows while it is read
            for i in options.get(o, []):
                if i in came_from:
                    continue
                came_from[i] = o
                if i in out_of:
                    queue.append(out_of[i])
                    continue
                while True:  # free partner: shift every leg along the path
                    prev = came_from[i]
                    freed = next((k for k, v in out_of.items() if v == prev), None)
                    out_of[i] = prev
                    if prev == start:
                        return True
                    del out_of[freed]
                    i = freed
        return False

    for o in sorted(options, key=lambda k: out_rank[k]):
        if o not in taken and _place(o):
            taken.add(o)

    matches = [
        ReconciliationMatch(outgoing[o], incoming[i],
                            abs((incoming[i].date - outgoing[o].date).days))
        for i, o in sorted(out_of.items(), key=lambda p: p[1])
    ]
    unmatched = [t for o, t in enumerate(outgoing) if o not in taken]
    unmatched += [t for i, t in enumerate(incoming) if i not in out_of]
    return matches, unmatched


def matched_leg_ids(matches: list[ReconciliationMatch]) -> list[str]:
    """Ids of both legs of every match (for ``TransactionRepo.mark_reconciled``)."""
    return [tid for m in matches for tid in (m.outgoing.id, m.incoming.id)]


def print_reconciliation_report(
        matches: list[ReconciliationMatch],
        unmatched: list[Transaction],
) -> str:
    """Return a text summary of reconciliation results."""
    lines = [
        f"{'=' * 60}",
        "  RECONCILIATION REPORT",
        f"{'=' * 60}",
        f"  Matched pairs  : {len(matches)}",
        f"  Unmatched items: {len(unmatched)}",
        f"{'=' * 60}",
    ]
    for m in matches:
        lines.append(
            f"  ✓ {m.outgoing.date}  ${abs(m.outgoing.amount):>10,.2f}"
            f"  [{m.outgoing.account_id[:8]}…] → [{m.incoming.account_id[:8]}…]"
            f"  (+{m.delta_days}d)"
        )
    if unmatched:
        lines.append("\n  ⚠ UNMATCHED TRANSFERS:")
        for t in unmatched:
            lines.append(
                f"    {t.date}  ${t.amount:>10,.2f}  {t.description[:50]}"
            )
    return "\n".join(lines)
