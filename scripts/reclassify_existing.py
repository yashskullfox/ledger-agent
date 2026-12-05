#!/usr/bin/env python3
"""
scripts/reclassify_existing.py  -  C-20 owner-run: re-apply current rules to stored rows
=========================================================================================
Import is idempotent per (account, period) and classification is persisted at import
time, so later rule improvements never reach rows imported earlier.  This thin wrapper
calls ``ledger_agent.core.api.reclassify_existing``.

Dry run (default): works on a throw-away copy of the DB; the real file is only read.
``--apply``: copies the DB to ``data/backups/`` first, then writes through
``TransactionRepo.update_coa_with_meta`` and runs ``api.post_import``.  Rows a person
(or the parser) coded, i.e. with a code but no classifier stamp, are skipped and counted.

Output is counts only: old -> new code pairs, flag changes, skipped-manual.

    python scripts/reclassify_existing.py --db data/db/financials.db [--year 2025]
    python scripts/reclassify_existing.py --db data/db/financials.db --apply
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


def format_report(res: dict) -> str:
    lines = [
        "reclassify_existing (C-20): " + ("APPLIED" if res["applied"] else "DRY RUN, no writes"),
        f"rows in scope: {res['candidates']}",
        f"skipped (manual / unstamped): {res['skipped_manual']}",
        f"kept (transfer with opposite leg): {res['kept_confirmed_transfer']}",
    ]
    lines.append("skipped split: not available (schema cannot tell person-coded from "
                 "parser-coded rows)")
    lines.append(f"kept (would demote to review): {res.get('kept_demote', 0)}")
    for pair, n in res.get("kept_demote_pairs", {}).items():
        lines.append(f"  kept-demote {pair}: {n}")
    for pair, n in res["code_changes"].items():
        lines.append(f"  {pair}: {n}")
    lines += [
        f"is_transfer true->false: {res['flag_true_to_false']}",
        f"is_transfer false->true: {res['flag_false_to_true']}",
        f"tags changed: {res['tags_changed']}",
        "post_import: " + ", ".join(f"{k}={v}" for k, v in res["post_import"].items()),
        ("changed" if res["applied"] else "would change") + f": {res['changed']}",
    ]
    aa = res.get("audit_after")
    if aa:
        lines.append(f"audit after: status={aa['status']} "
                     f"transfer_matching={aa['transfer_matching']} "
                     f"unmatched_legs={aa['unmatched_legs']}")
    if res["applied"]:
        lines.append(f"backup created: {res['backup_created']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="C-20: re-apply current classification rules.")
    ap.add_argument("--db", type=Path, required=True, help="SQLite DB (never defaulted).")
    ap.add_argument("--year", type=int, default=None, help="Limit to one fiscal year.")
    ap.add_argument("--entity", default=None, help="Limit to one entity id.")
    ap.add_argument("--apply", action="store_true", help="Write (default: dry run).")
    ap.add_argument("--include-unversioned", action="store_true",
                    help="Also re-classify rows with a code but no classifier stamp.")
    args = ap.parse_args(argv)
    if not args.db.is_file():
        print("error: --db does not point to an existing file", file=sys.stderr)
        return 2
    prev = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        from ledger_agent.core import api

        res = api.reclassify_existing(
            entity_id=args.entity, fiscal_year=args.year, apply=args.apply,
            db_path=args.db, include_unversioned=args.include_unversioned,
        )
    except (sqlite3.Error, OSError) as exc:
        print(f"error: database not usable ({type(exc).__name__})", file=sys.stderr)
        return 2
    finally:
        logging.disable(prev)
    print(format_report(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
