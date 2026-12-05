"""C-08 owner-draw re-import check (OWNER-RUN).

Owner command (statements folder path of your choice):

    .venv/bin/python scripts/owner_draw_reimport_check.py --statements statements/

Re-parses the statements folder into a TEMPORARY database (created under the system
temp dir and deleted on exit; the configured real DB is never opened or written),
applies classification, and prints counts only:

    outgoing brokerage transfers, how many reference an account, how many matched
    the owner-draw list (coded 3040), how many tagged owner_draw_candidate.

No descriptions, digits or amounts are printed.  App logging is disabled.
If the counts look right, re-import into the real DB yourself
(``./run.sh scan ... --force``) and re-run parity + self-audit.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))


def count_transfers(db_path: Path) -> dict[str, int]:
    """Counts over outgoing brokerage transfer rows in ``db_path`` (never printed raw)."""
    from ledger_agent.core.intelligence.owner_draws import (
        OWNER_DRAW_CANDIDATE_TAG,
        OWNER_DRAW_CODE,
        account_refs,
    )

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT t.description, t.raw_description, t.coa_code, t.tags"
            " FROM transactions t JOIN accounts a ON a.id = t.account_id"
            " WHERE a.account_type = 'brokerage'"
            " AND CAST(t.amount AS REAL) < 0"
            " AND (t.is_transfer = 1 OR t.transaction_type = 'transfer_out'"
            "      OR t.coa_code IN ('9000', ?))",
            (OWNER_DRAW_CODE,),
        ).fetchall()
    finally:
        conn.close()
    out = {"outgoing_brokerage_transfers": len(rows), "reference_an_account": 0,
           "matched_owner_draw_list": 0, "tagged_owner_draw_candidate": 0}
    for desc, raw, coa, tags in rows:
        try:
            tag_list = json.loads(tags or "[]")
        except ValueError:
            tag_list = []
        matched = coa == OWNER_DRAW_CODE
        candidate = OWNER_DRAW_CANDIDATE_TAG in tag_list
        # A reference may have been read from the wrapped line (parse-time context) and
        # not stored in the description; matched/candidate rows prove one was found.
        if account_refs(f"{desc or ''} {raw or ''}") or matched or candidate:
            out["reference_an_account"] += 1
        out["matched_owner_draw_list"] += int(matched)
        out["tagged_owner_draw_candidate"] += int(candidate)
    return out


def run(statements: Path, out, inspect=None) -> int:
    """``inspect(tmp_db, report)``, when given, runs before the temp DB is deleted."""
    from ledger_agent.core import api
    from ledger_agent.core.database import _resolve_db_path, init_db

    real_db = _resolve_db_path(None).resolve()
    prev_env = os.environ.get("FI_DB_PATH")
    with tempfile.TemporaryDirectory(prefix="c08-reimport-") as tmp:
        tmp_db = Path(tmp) / "reimport.db"
        if tmp_db.resolve() == real_db:  # cannot happen; guard anyway
            print("error: temporary DB resolves to the configured DB", file=out)
            return 2
        os.environ["FI_DB_PATH"] = str(tmp_db)
        # Classification during import also LEARNS into the classifier memory file (a
        # process-wide singleton bound to the real file at import time).  Swap in a
        # temporary copy, so classification behaves as on the real system but nothing
        # is written back to the real memory file.
        from ledger_agent.core.intelligence import memory as mem_mod

        real_mem_file = Path(mem_mod.MEMORY_FILE)
        tmp_mem_file = Path(tmp) / "classification_memory.json"
        if real_mem_file.is_file():
            shutil.copy2(real_mem_file, tmp_mem_file)
        prev_mem = mem_mod._memory
        mem_mod._memory = mem_mod.ClassificationMemory(tmp_mem_file)
        try:
            if _resolve_db_path(None).resolve() == real_db:
                print("error: could not redirect to a temporary DB", file=out)
                return 2
            init_db()
            report = api.import_statements(statements)
            counts = count_transfers(tmp_db)
            if inspect is not None:
                inspect(tmp_db, report)
        finally:
            mem_mod._memory = prev_mem
            if prev_env is None:
                os.environ.pop("FI_DB_PATH", None)
            else:
                os.environ["FI_DB_PATH"] = prev_env
    print(f"statements imported={report.imported} skipped={report.skipped} "
          f"failed={report.failed}", file=out)
    for key, value in counts.items():
        print(f"{key}={value}", file=out)
    return 0


def main(argv: list[str] | None = None, out=None) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--statements", type=Path, required=True,
                    help="folder of statement PDFs to re-parse")
    args = ap.parse_args(argv)
    if not args.statements.expanduser().is_dir():
        print("error: statements folder not found", file=out)
        return 2
    prev_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        return run(args.statements.expanduser(), out)
    finally:
        logging.disable(prev_disable)


if __name__ == "__main__":
    sys.exit(main())
