"""
accounting/continuity.py  –  Per-account period continuity (R-02, supersedes ARCH-31 booking)

Continuity means: for each account, the opening balance of statement N equals the closing
balance of statement N-1 (January is seeded by the prior year's December).  Normal activity
is NOT a discontinuity.  Breaks are REPORTED ONLY — nothing here writes to the database and
no prior-period adjustment entries are ever booked (owner decision D4).

Pure module: reads SQLite via a connection passed in (or ``get_conn``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

TOLERANCE = Decimal("0.01")


def _dec(v) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except Exception:
        return None


def _next_period(p: str) -> str:
    y, m = int(p[:4]), int(p[5:7]) + 1
    if m == 13:
        y, m = y + 1, 1
    return f"{y}-{m:02d}"


def _snapshots(conn, entity_id: str, fiscal_year: int):
    return conn.execute(
        "SELECT s.account_id, a.account_type, s.statement_period, "
        "       s.beginning_balance, s.ending_balance, s.period_start "
        "FROM account_snapshots s JOIN accounts a ON a.id = s.account_id "
        "WHERE a.entity_id = ? AND s.statement_period LIKE ? "
        "ORDER BY s.account_id, s.statement_period",
        (entity_id, f"{fiscal_year}-%"),
    ).fetchall()


@dataclass
class ContinuityResult:
    """breaks: opening != prior closing; gaps: a month missing; checked: pairs compared."""

    breaks: list[dict] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    checked: int = 0


def find_continuity(conn, entity_id: str, fiscal_year: int) -> ContinuityResult:
    """Per-account opening(N) vs closing(N-1) for one fiscal year (read-only)."""
    res = ContinuityResult()
    prev: dict[str, tuple[str, Decimal | None]] = {}
    # Seed with the prior year's December so the January opening can be verified.
    prior_dec = [
        r for r in _snapshots(conn, entity_id, fiscal_year - 1)
        if r[2] == f"{fiscal_year - 1}-12"
    ]
    for aid, _typ, per, _beg, end, _start in prior_dec:
        prev[aid] = (per, _dec(end))
    for aid, typ, per, beg, end, start in _snapshots(conn, entity_id, fiscal_year):
        if aid in prev:
            pper, pend = prev[aid]
            b = _dec(beg)
            # C-36: a statement covering several months follows on from its first month.
            first, due = start or per, _next_period(pper)
            if first < due <= per:
                pass  # overlaps the previous statement: the openings are not comparable
            elif due != first:
                res.gaps.append({"account_id": aid, "account_type": typ,
                                 "from_period": pper, "to_period": first})
            elif b is not None and pend is not None:
                res.checked += 1
                diff = (b - pend).quantize(Decimal("0.01"))
                if abs(diff) > TOLERANCE:
                    res.breaks.append({"account_id": aid, "account_type": typ, "period": per,
                                       "opening_minus_prior_closing": str(diff)})
        prev[aid] = (per, _dec(end))
    return res


def list_discontinuities(entity_id: str, fiscal_year: int) -> list[dict]:
    """Per-account continuity breaks for a fiscal year. Report only; writes nothing."""
    from ledger_agent.core.database import get_conn

    with get_conn() as conn:
        return find_continuity(conn, entity_id, fiscal_year).breaks
