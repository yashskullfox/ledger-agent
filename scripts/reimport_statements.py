#!/usr/bin/env python3
"""
scripts/reimport_statements.py  -  R-15 owner-run: re-import already-imported statements
=======================================================================================
``import_statements`` skips any (account, period) already stored, so parser fixes never
reach the DB.  This thin wrapper calls ``ledger_agent.core.api.reimport_statements``:
the named PDFs' stored transactions, snapshot and registry row are replaced by a fresh
parse, and codes already on matching rows (date, amount, normalised description) survive.

Dry run (default): works on a throw-away copy of the DB; the real file is only read.
``--apply``: copies the DB to ``data/backups/`` first, then writes.

Output is counts, status words and ``tieout_after=<bool>`` only.

    python scripts/reimport_statements.py --db data/db/financials.db PATH [PATH ...]
    python scripts/reimport_statements.py --db data/db/financials.db --apply PATH
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _tie_word(v) -> str:
    return "n/a" if v is None else str(bool(v)).lower()


def format_report(res: dict) -> str:
    lines = ["reimport_statements (R-15): "
             + ("APPLIED" if res["applied"] else "DRY RUN, no writes")]
    for n, st in enumerate(res["statements"], 1):
        lines.append(
            f"statement {n}: status={st['status']} parser={st['parser']} "
            f"period={st['period']} removed={st['removed']} added={st['added']} "
            f"codes_restored={st['codes_restored']} "
            f"codes_restored_fallback={st['codes_restored_fallback']} "
            f"unmatched_old={st['unmatched_old']} unmatched_new={st['unmatched_new']} "
            f"lost_specific={st['lost_specific']} "
            f"tieout_before={_tie_word(st['tieout_before'])} "
            f"tieout_after={_tie_word(st['tieout_after'])}")
    t = res["totals"]
    lines.append(f"totals: removed={t['removed']} added={t['added']} "
                 f"codes_restored={t['codes_restored']} "
                 f"codes_restored_fallback={t['codes_restored_fallback']} "
                 f"unmatched_old={t['unmatched_old']} unmatched_new={t['unmatched_new']} "
                 f"lost_specific={t['lost_specific']}")
    if res["applied"]:
        lines.append(f"backup created: {res['backup_created']}")
    return "\n".join(lines)


def format_trade_terms(res: dict) -> str:
    """C-26 counts; kept out of ``format_report``, whose lines goal_check allow-lists."""
    line = f"trade_terms_refreshed={res['totals']['trade_terms_refreshed']}"
    if not res["applied"]:
        line += f" trade_term_unknown_after={res['trade_term_unknown_after']}"
    return line


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="R-15: replace stored parses of named statements.")
    ap.add_argument("--db", type=Path, required=True, help="SQLite DB (never defaulted).")
    ap.add_argument("--apply", action="store_true", help="Write (default: dry run).")
    ap.add_argument("paths", nargs="+", type=Path, help="Statement PDFs or folders of PDFs.")
    args = ap.parse_args(argv)
    if not args.db.is_file():
        print("error: --db does not point to an existing file", file=sys.stderr)
        return 2
    prev = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        from ledger_agent.core import api

        res = api.reimport_statements(args.paths, dry_run=not args.apply, db_path=args.db)
    except (sqlite3.Error, OSError) as exc:
        print(f"error: database not usable ({type(exc).__name__})", file=sys.stderr)
        return 2
    finally:
        logging.disable(prev)
    print(format_report(res))
    print(format_trade_terms(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
