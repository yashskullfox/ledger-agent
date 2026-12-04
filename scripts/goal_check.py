#!/usr/bin/env python3
"""
scripts/goal_check.py  –  safe "re-check all around" of the goal against the real data.

Prints ONLY status words, check names and booleans: never amounts, names, descriptions,
account numbers or ids.  Safe by construction (2026-12-03 incident: app log records carried
real figures into a reviewer's context):
  * all logging is disabled before the core is imported;
  * stdout/stderr are swallowed while core code runs; only this script's own lines print;
  * the real DB is opened by the core's normal read paths (no writes besides the audit log
    under data/, which every core call already writes).

Usage:
  python scripts/goal_check.py                 # current and previous fiscal year
  python scripts/goal_check.py 2025 2026       # specific years
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import logging
import os
import sys
from pathlib import Path

logging.disable(logging.CRITICAL)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@contextlib.contextmanager
def _silenced():
    """Swallow anything core code prints or logs while it runs."""
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        yield


def _audit_line(api, fy: int) -> str:
    try:
        with _silenced():
            r = api.audit_year(fy)
    except Exception as exc:  # noqa: BLE001 — report the type only
        return f"FY{fy} audit: unavailable ({type(exc).__name__})"
    checks = ", ".join(f"{c['name']}={c['status']}" for c in r.get("checks", []))
    return f"FY{fy} audit: {r.get('status')} | {checks}"


def _lines_tie(api, fy: int) -> str:
    from decimal import Decimal

    try:
        with _silenced():
            f = api.generate_form_1065(fy, allow_partial=True)
    except Exception as exc:  # noqa: BLE001
        return f"FY{fy} form1065: unavailable ({type(exc).__name__})"
    lines = {k: Decimal(str(v)) for k, v in (f.deduction_lines or {}).items()}
    detail = sum((Decimal(str(v)) for v in (f.other_deductions_detail or {}).values()),
                 Decimal("0"))
    tie = sum(lines.values(), Decimal("0")) == Decimal(str(f.total_deductions))
    other = detail == lines.get("20_other_deductions", Decimal("0"))
    return (f"FY{fy} form1065: lines tie to total deductions={tie}; "
            f"line-20 detail ties={other}; provisional={bool(getattr(f, 'provisional', False))}")


def _transfer_triage(api, fy: int) -> list[str]:
    """Counts-only triage of the self-audit's unmatched transfer legs for *fy*.

    For each unmatched leg: direction, account type, whether it sits within 7 days of the
    year boundary, and whether an opposite-amount leg (same absolute amount, ±5 days) exists
    (a) in the same entity but NOT flagged as a transfer (unconfirmed candidate / classification),
    (b) in another entity (cross-entity: not an internal transfer by design), or
    (c) only outside the fiscal year (year-boundary pairing).  Prints counts, never values.
    """
    import sqlite3
    from collections import Counter
    from datetime import date
    from decimal import Decimal

    from ledger_agent.core.database import _resolve_db_path

    with _silenced():
        r = api.audit_year(fy)
    chk = next((c for c in r.get("checks", []) if c["name"] == "transfer_matching"), None)
    legs = [d for d in (chk or {}).get("details", []) if d.get("kind") == "unmatched"]
    if not legs:
        return [f"FY{fy} transfers: unmatched legs=0"]
    db = _resolve_db_path(None).resolve()
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
    try:
        acct = {a: (e, t) for a, e, t in con.execute(
            "SELECT id, entity_id, account_type FROM accounts")}
        rows = con.execute(
            "SELECT account_id, date, amount, is_transfer FROM transactions").fetchall()
    finally:
        con.close()

    def _d(s: str) -> date:
        return date.fromisoformat(str(s)[:10])

    c: Counter[str] = Counter()
    for leg in legs:
        amt, when = Decimal(leg["amount"]), _d(leg["date"])
        ent, typ = acct.get(leg["account_id"], ("?", "?"))
        c[f"direction={'out' if amt < 0 else 'in'} account_type={typ}"] += 1
        if (when - date(fy, 1, 1)).days < 7 or (date(fy, 12, 31) - when).days < 7:
            c["near year boundary (7 days)"] += 1
        same_unflagged = other_entity = outside_year = False
        for a_id, d_s, a_amt, is_x in rows:
            if a_id == leg["account_id"] or Decimal(str(a_amt)) != -amt:
                continue
            od = _d(d_s)
            if abs((od - when).days) > 5:
                continue
            o_ent = acct.get(a_id, ("?", "?"))[0]
            if od.year != fy:
                outside_year = True
            elif o_ent != ent:
                other_entity = True
            elif not is_x:
                same_unflagged = True
        c["opposite leg in same entity, not flagged as transfer"] += same_unflagged
        c["opposite leg only in another entity"] += other_entity and not same_unflagged
        c["opposite leg only outside the fiscal year"] += outside_year and not (
            same_unflagged or other_entity)
        c["no opposite leg anywhere (external / missing statement)"] += not (
            same_unflagged or other_entity or outside_year)
    out = [f"FY{fy} transfers: unmatched legs={len(legs)}"]
    out += [f"FY{fy} transfers: {k}: {v}" for k, v in sorted(c.items()) if v]
    return out


def main(argv: list[str]) -> int:
    if argv[:1] == ["--transfers"]:
        with _silenced():
            from ledger_agent.core import api
        for fy in [int(a) for a in argv[1:]] or [dt.date.today().year - 1]:
            for line in _transfer_triage(api, fy):
                print(line)
        return 0
    years = [int(a) for a in argv] or [dt.date.today().year - 1, dt.date.today().year]
    with _silenced():
        from ledger_agent.core import api, privacy
        from ledger_agent.core import config as cfg

    for fy in years:
        print(_audit_line(api, fy))
        print(_lines_tie(api, fy))
    with _silenced():
        unavailable = privacy.protected_names_unavailable()
    print("goal7 names configured: "
          f"entity={bool(cfg.PRIVACY_ENTITY_NAME or os.environ.get('FI_PRIVACY_ENTITY_NAME'))} "
          f"partner_1={bool(os.environ.get('FI_PARTNER_1_NAME'))} "
          f"partner_2={bool(os.environ.get('FI_PARTNER_2_NAME'))}")
    print(f"goal7 protected-name list unreadable (fails closed): {unavailable}")
    print(f"goal7 egress mode: {cfg.AI_EGRESS_MODE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
