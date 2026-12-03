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


def main(argv: list[str]) -> int:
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
