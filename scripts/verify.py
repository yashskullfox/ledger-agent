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
  python scripts/verify.py --py-min /path/python # also run the full suite under another (minimum) Python
  python scripts/verify.py --release             # everything above + the release.yml smoke steps
  python scripts/verify.py --quick               # skip the integration/architecture run

Never prints values: test tails, counts and hashes only.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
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


def _jdk_major() -> int | None:
    try:
        p = subprocess.run(["java", "-version"], capture_output=True, text=True)
    except OSError:
        return None
    m = re.search(r'version "(\d+)', p.stdout + p.stderr)
    return int(m.group(1)) if m else None


def _release_checks(py: str) -> bool:
    """Local mirror of the release.yml smoke steps; webapp skipped without JDK >= 21."""
    ok = _step("mcp privacy:", [py, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                "tests/unit/test_mcp_privacy_unit.py"])
    ok &= _step("release test:", [py, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                  "tests/architecture/test_release_pipeline.py",
                                  "tests/architecture/test_core_purity.py"])
    with tempfile.TemporaryDirectory() as d:
        zp = Path(d) / "mcp-dryrun.zip"
        try:
            n = 0
            with zipfile.ZipFile(zp, "w") as z:
                for rel in ("ledger_agent/mcp", "ledger_agent/core", "ledger_agent/bridge",
                            "packaging/mcp"):
                    for f in sorted((ROOT / rel).rglob("*")):
                        if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc":
                            z.write(f, f.relative_to(ROOT).as_posix())
                            n += 1
            good = n > 0
        except OSError:
            good = False
        print(f"{'mcp zip:':<13}{'dry-run packaged ' + str(n) + ' files' if good else 'FAILED'}")
        ok &= good
    jdk = _jdk_major()
    if jdk is None or jdk < 21:
        print(f"{'webapp:':<13}skipped (needs JDK 21)")
    else:
        ok &= _step("webapp:", ["./mvnw", "-q", "verify"], cwd=ROOT / "webapp")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paths", nargs="*", default=[])
    ap.add_argument("--py-min", default=None)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--release", action="store_true",
                    help="also run the release.yml smoke steps (X-14) after the normal checks")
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
    if a.py_min:
        with tempfile.TemporaryDirectory() as d:
            ok &= _step("py-min:", [a.py_min, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider",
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
    # X-14: --release adds what release.yml runs on every PR, so a local PASS means the
    # PR checks (and therefore main) should pass too.
    if a.release:
        ok &= _release_checks(py)
    print("RESULT:      " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
