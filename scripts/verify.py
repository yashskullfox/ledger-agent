#!/usr/bin/env python3
"""
scripts/verify.py  –  one-command review check for the concertmaster (and anyone).

Runs, with compact output (one line each):
  ruff · full pytest · integration+architecture pytest · redaction scanner (all tracked files,
  plus any --paths, plus the Phase-14 section of the scan-exempt work record) · real-DB
  `transactions` fingerprint before/after the test runs (read-only; skipped if no DB).

Usage:
  python scripts/verify.py                       # everything
  python scripts/verify.py --paths a.py b.md     # also scan these (e.g. new untracked files)
  python scripts/verify.py --py310 /path/python  # also run the full suite under Python 3.10
  python scripts/verify.py --quick               # skip the integration/architecture run

Never prints values: test tails, counts and hashes only.
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "db" / "financials.db"
WORK_RECORD = ROOT / "docs" / "requirement-and-review-feedback.md"


def _run(cmd: list[str], cwd: Path = ROOT) -> tuple[int, str, list[str]]:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    out = (p.stdout + p.stderr).strip().splitlines()
    # Test IDs only (pytest -rf "FAILED path::name - ..."), never assertion text: a failing
    # privacy test's message could quote the value it caught.
    failed = [ln.split(" - ")[0] for ln in out if ln.startswith(("FAILED ", "ERROR "))]
    return p.returncode, (out[-1] if out else ""), failed


def _step(label: str, cmd: list[str], cwd: Path = ROOT) -> bool:
    t0 = time.monotonic()
    rc, line, failed = _run(cmd, cwd)
    print(f"{label:<13}{line}  [{time.monotonic() - t0:.0f}s]", flush=True)
    for f in failed[:20]:
        print(f"{'':<13}{f}", flush=True)
    return rc == 0


def _fingerprint() -> str:
    if not DB.exists():
        return "no-db"
    con = sqlite3.connect(f"{DB.as_uri()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT * FROM transactions ORDER BY id").fetchall()
    finally:
        con.close()
    return hashlib.sha256(repr(rows).encode()).hexdigest()[:12]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paths", nargs="*", default=[])
    ap.add_argument("--py310", default=None)
    ap.add_argument("--quick", action="store_true")
    a = ap.parse_args()
    py = sys.executable
    ok = True

    t0 = time.monotonic()
    fp_before = _fingerprint()
    print(f"{'fingerprint:':<13}{fp_before}  [{time.monotonic() - t0:.0f}s]", flush=True)
    ok &= _step("ruff:", [py, "-m", "ruff", "check", "."])
    ok &= _step("pytest:", [py, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider"])
    if not a.quick:
        ok &= _step("int+arch:", [py, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider",
                                  "tests/integration/", "tests/architecture/"])
    if a.py310:
        with tempfile.TemporaryDirectory() as d:
            ok &= _step("py3.10:", [a.py310, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider",
                                    str(ROOT / "tests"), f"--rootdir={ROOT}"], cwd=Path(d))
    fp_after = _fingerprint()
    same = fp_before == fp_after
    print(f"real DB:     transactions fingerprint {'unchanged' if same else 'CHANGED'} ({fp_after})")
    ok &= same

    scan = [py, "scripts/check_doc_redaction.py", "--strict"]
    ok &= _step("scan tracked:", scan + ["--all-tracked"])
    extra = list(a.paths)
    with tempfile.TemporaryDirectory() as d:
        if WORK_RECORD.exists():
            text = WORK_RECORD.read_text(encoding="utf-8")
            if "## Phase 14" in text:
                sec = Path(d) / "phase14.md"
                sec.write_text(text[text.index("## Phase 14"):], encoding="utf-8")
                extra.append(str(sec))
        if extra:
            ok &= _step("scan extra:", scan + ["--paths", *extra])
    print("RESULT:      " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
