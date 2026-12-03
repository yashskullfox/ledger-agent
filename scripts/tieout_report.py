"""R-01 bank tie-out break report (OWNER-RUN, read-only).

Owner command:

    .venv/bin/python scripts/tieout_report.py --year 2026

Finds checking/savings statements where opening balance + sum(transactions) differs
from the closing balance by more than a cent, so the responsible parser can be fixed.

stdout carries only: account_type, period, parser_id, txn_count, sign of the diff
(+ / -) and totals.  No amounts, descriptions, names or account identifiers.
Full detail (ids, balances, per-transaction rows) is written to
``data/exports/tieout-<year>.json`` (gitignored).  The database is opened with
SQLite ``mode=ro``; nothing is ever written to it.  App logging is disabled.

Options: --db PATH (default: FI_DB_PATH or data/db/financials.db),
         --export-dir DIR (default: data/exports).
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

TIEOUT_TYPES = ("checking", "savings")
TOLERANCE = Decimal("0.01")


def _dec(value):
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def find_breaks(db_path: Path, year: int) -> tuple[list[dict], dict]:
    """Return (breaks, counts). ``breaks`` carry full detail; callers must not print it."""
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        snaps = conn.execute(
            "SELECT s.account_id, s.statement_period, s.beginning_balance, s.ending_balance,"
            " a.account_type, a.institution, a.account_number_masked"
            " FROM account_snapshots s JOIN accounts a ON a.id = s.account_id"
            " WHERE s.statement_period LIKE ? ORDER BY a.account_type, s.statement_period",
            (f"{year}-%",),
        ).fetchall()
        counts = {"checked": 0, "ties": 0, "breaks": 0, "not_checkable": 0}
        breaks: list[dict] = []
        for s in snaps:
            beg, end = _dec(s["beginning_balance"]), _dec(s["ending_balance"])
            if s["account_type"] not in TIEOUT_TYPES or beg is None or end is None:
                counts["not_checkable"] += 1
                continue
            rows = conn.execute(
                "SELECT date, description, amount FROM transactions"
                " WHERE account_id=? AND statement_period=? ORDER BY date, id",
                (s["account_id"], s["statement_period"]),
            ).fetchall()
            total = sum((Decimal(str(r["amount"])) for r in rows), Decimal("0"))
            diff = (beg + total - end).quantize(Decimal("0.01"))
            counts["checked"] += 1
            if abs(diff) <= TOLERANCE:
                counts["ties"] += 1
                continue
            counts["breaks"] += 1
            parsers = [
                r[0] for r in conn.execute(
                    "SELECT DISTINCT parser_id FROM imported_statements"
                    " WHERE account_id=? AND statement_period=? ORDER BY parser_id",
                    (s["account_id"], s["statement_period"]),
                ).fetchall()
            ]
            breaks.append({
                "account_type": s["account_type"],
                "period": s["statement_period"],
                "parser_id": ",".join(parsers) or "unknown",
                "txn_count": len(rows),
                "sign": "+" if diff > 0 else "-",
                # --- detail below goes to the export file only ---
                "account_id": s["account_id"],
                "institution": s["institution"],
                "account_number_masked": s["account_number_masked"],
                "opening": str(beg),
                "closing": str(end),
                "transactions_total": str(total),
                "diff": str(diff),
                "transactions": [
                    {"date": r["date"], "description": r["description"],
                     "amount": str(r["amount"])} for r in rows
                ],
            })
        return breaks, counts
    finally:
        conn.close()


def main(argv: list[str] | None = None, out=None) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--year", type=int, required=True)
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--export-dir", type=Path, default=None)
    args = ap.parse_args(argv)

    prev_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        if args.db is None:
            from ledger_agent.core.database import _resolve_db_path
            db_path = _resolve_db_path(None)
        else:
            db_path = args.db
        if not Path(db_path).exists():
            print("error: database file not found", file=out)
            return 2
        export_dir = args.export_dir or (REPO / "data" / "exports")
        try:
            breaks, counts = find_breaks(db_path, args.year)
        except sqlite3.Error as exc:
            print(f"error: could not read database ({type(exc).__name__})", file=out)
            return 2

        export_dir.mkdir(parents=True, exist_ok=True)
        export = export_dir / f"tieout-{args.year}.json"
        export.write_text(json.dumps(
            {"year": args.year, "counts": counts, "breaks": breaks}, indent=2))

        print("account_type | period | parser_id | txn_count | diff_sign", file=out)
        for b in breaks:
            print(f"{b['account_type']} | {b['period']} | {b['parser_id']} | "
                  f"{b['txn_count']} | {b['sign']}", file=out)
        print(f"checked={counts['checked']} ties={counts['ties']} "
              f"breaks={counts['breaks']} not_checkable={counts['not_checkable']}", file=out)
        try:
            shown = export.relative_to(REPO)
        except ValueError:
            shown = Path("<export-dir>") / export.name
        print(f"detail written to {shown}", file=out)
        return 0
    finally:
        logging.disable(prev_disable)


if __name__ == "__main__":
    sys.exit(main())
