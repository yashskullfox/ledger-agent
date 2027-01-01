#!/usr/bin/env python3
"""
scripts/verify.py  –  one-command review check for the concertmaster (and anyone).

Runs, with compact output (one line each):
  ruff · ONE full pytest run (int+arch counts are derived from its junit XML) · redaction scanner (all tracked files,
  plus any --paths, plus the Phase-14 section of the scan-exempt work record) · real-DB
  `transactions` fingerprint before/after the test runs (read-only; skipped if no DB).

Usage:
  python scripts/verify.py                       # everything
  python scripts/verify.py --paths a.py b.md     # also scan these (e.g. new untracked files)
  python scripts/verify.py --py-min /path/python # also run the full suite under another (minimum) Python
  python scripts/verify.py --release             # what a PR runs, on a clean checkout: everything
                                                 # above + release.yml smoke steps + a clean-tree
                                                 # venv run (ruff, pytest, webapp ITs; JDK 21 found
                                                 # via FI_JDK21_HOME, JAVA_HOME, java_home, PATH)
  python scripts/verify.py --committed           # ONLY: ruff + pytest on what HEAD contains (what CI
                                                 # checks out), and name uncommitted source files
  python scripts/verify.py --committed index     # same for the staged files, before committing
  python scripts/verify.py --quick               # ignore tests/integration in the pytest run

Never prints values: test tails, counts and hashes only.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "db" / "financials.db"
WORK_RECORD = ROOT / "docs" / "requirement-and-review-feedback.md"


def _run(cmd: list[str], cwd: Path = ROOT,
         env: dict[str, str] | None = None) -> tuple[int, str, list[str]]:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=env)
    out = (p.stdout + p.stderr).strip().splitlines()
    # Test IDs only (pytest -rf "FAILED path::name - ..."), never assertion text: a failing
    # privacy test's message could quote the value it caught.
    failed = [ln.split(" - ")[0] for ln in out if ln.startswith(("FAILED ", "ERROR "))]
    return p.returncode, (out[-1] if out else ""), failed


def _step(label: str, cmd: list[str], cwd: Path = ROOT,
          env: dict[str, str] | None = None) -> bool:
    t0 = time.monotonic()
    rc, line, failed = _run(cmd, cwd, env)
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


def _jdk_major(java: str = "java") -> int | None:
    try:
        p = subprocess.run([java, "-version"], capture_output=True, text=True)
    except OSError:
        return None
    m = re.search(r'version "(\d+)', p.stdout + p.stderr)
    return int(m.group(1)) if m else None


def _find_jdk21() -> tuple[bool, str | None]:
    """(found, JAVA_HOME or None for `java` on PATH). Order: FI_JDK21_HOME, JAVA_HOME,
    macOS java_home -v 21, then PATH. A candidate counts only if it really is >= 21."""
    homes = [os.environ.get("FI_JDK21_HOME"), os.environ.get("JAVA_HOME")]
    try:
        p = subprocess.run(["/usr/libexec/java_home", "-v", "21"], capture_output=True, text=True)
        homes.append(p.stdout.strip() if p.returncode == 0 else None)
    except OSError:
        pass
    for h in homes:
        if h and (jv := _jdk_major(str(Path(h) / "bin" / "java"))) and jv >= 21:
            return True, h
    if (jv := _jdk_major()) and jv >= 21:
        return True, None
    return False, None


def _clean_tree_files() -> tuple[list[str], int]:
    """Files a commit would carry (tracked + untracked-not-ignored), and the untracked count."""
    def ls(*extra: str) -> list[str]:
        p = subprocess.run(["git", "ls-files", "-z", *extra], cwd=ROOT, capture_output=True,
                           text=True, encoding="utf-8")
        return [f for f in p.stdout.split("\0") if f]
    untracked = ls("--others", "--exclude-standard")
    files = sorted({f for f in ls("--cached") + untracked if (ROOT / f).is_file()})
    return files, len([f for f in untracked if (ROOT / f).is_file()])


def _leaked(rel: str) -> bool:
    """True if a gitignored-kind file (data, env, venv, real private) is in the copy."""
    parts = Path(rel).parts
    return (parts[0] in ("data", ".venv") or Path(rel).name == ".env"
            or (parts[0] == "private" and rel != "private/institutions.example.py"
                and not rel.endswith(".gitkeep")))


# Clean-tree subprocesses never get the caller's PATH: an activated repo .venv puts a python
# first whose editable ledger_agent resolves to the working tree and its real database
# (2026-12-04: PythonBridgeIT started a real bridge that way).
_SYS_PATH = os.pathsep.join(["/usr/bin", "/bin", "/usr/sbin", "/sbin"])


def _python_imports_ledger(cwd: Path, env: dict[str, str]) -> str | None:
    """The first python/python3 on env's PATH that can import ledger_agent from *cwd*."""
    for cmd in ("python3", "python"):
        exe = shutil.which(cmd, path=env["PATH"])
        if exe and subprocess.run([exe, "-c", "import ledger_agent"], cwd=cwd, env=env,
                                  capture_output=True).returncode == 0:
            return exe
    return None


def _webapp_report(webapp: Path) -> tuple[str, list[str], bool]:
    """Counts, failing test ids and whether PythonBridgeIT ran, from the XML reports only.
    Report bodies (system-out, failure messages) are never printed."""
    import xml.etree.ElementTree as ET  # noqa: N817

    n = skipped = fails = 0
    failed: list[str] = []
    bridge_ran = False
    for x in sorted(webapp.glob("target/*-reports/TEST-*.xml")):
        suite = ET.parse(x).getroot()
        t, s = int(suite.get("tests", 0)), int(suite.get("skipped", 0))
        f = int(suite.get("failures", 0)) + int(suite.get("errors", 0))
        n, skipped, fails = n + t, skipped + s, fails + f
        if suite.get("name", "").endswith("PythonBridgeIT") and t > s:
            bridge_ran = True
        for case in suite.iter("testcase"):
            if case.find("failure") is not None or case.find("error") is not None:
                failed.append(f"{case.get('classname', '?')}.{case.get('name', '?')}")
    return f"{n} tests ({skipped} skipped), {fails} failures", failed, bridge_ran


def _clean_tree_checks(d: Path, jdk: tuple[bool, str | None]) -> bool:
    """What a PR runs, on a clean checkout: files a commit would carry, a fresh venv from the
    requirements files, ruff + pytest in a minimal env, then the webapp ITs (never the working
    tree, whose webapp/../.venv talks to the real database)."""
    files, n_untracked = _clean_tree_files()
    tree = d / "tree"
    for rel in files:
        dst = tree / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    leaks = sum(_leaked(f) for f in files)
    print(f"{'clean tree:':<13}{len(files)} files ({n_untracked} untracked: the owner must "
          f"commit them too); ignored-kind files in copy: {leaks}", flush=True)
    if leaks:
        return False
    venv = d / "venv"          # outside the tree: webapp/../.venv must not exist there
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    reqs = ["-r", str(tree / "requirements.txt"), "-r", str(tree / "requirements-dev.txt")]
    if Path(uv).exists():
        rc1, _, _ = _run([uv, "venv", "--python", sys.executable, str(venv)], tree)
        rc2, _, _ = _run([uv, "pip", "install", "--python", str(venv / "bin" / "python"), *reqs],
                         tree)
    else:
        rc1, _, _ = _run([sys.executable, "-m", "venv", str(venv)], tree)
        rc2, _, _ = _run([str(venv / "bin" / "python"), "-m", "pip", "install", "-q", *reqs],
                         tree)
    if rc1 or rc2:
        print(f"{'clean venv:':<13}FAILED to build", flush=True)
        return False
    vpy = str(venv / "bin" / "python")
    home = d / "home"
    home.mkdir()
    env = {"PATH": os.pathsep.join([str(venv / "bin"), _SYS_PATH]), "HOME": str(home),
           "FI_AUDIT_DISABLED": "1", "PYTHONWARNDEFAULTENCODING": "1", "PYTHONNOUSERSITE": "1"}
    ok = _step("clean ruff:", [vpy, "-m", "ruff", "check", "."], tree, env)
    ok &= _step("clean pytest:", [vpy, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider"],
                tree, env)
    if not jdk[0]:
        print(f"{'webapp:':<13}NOT RUN (no JDK 21) \u2014 CI will run 24 ITs you have not")
        return ok
    java_bin = str(Path(jdk[1] or Path(shutil.which("java") or "/usr/bin/java").parent.parent)
                   / "bin")
    # Real HOME only for the ~/.m2 cache; no venv on PATH, no user site-packages.
    menv = {"PATH": os.pathsep.join([java_bin, _SYS_PATH]), "HOME": str(Path.home()),
            "PYTHONNOUSERSITE": "1", "FI_AUDIT_DISABLED": "1"}
    if jdk[1]:
        menv["JAVA_HOME"] = jdk[1]
    wd = tree / "webapp"
    bad = _python_imports_ledger(wd, menv)
    if bad or (tree / ".venv").exists():
        print(f"{'webapp:':<13}REFUSED: a python on the Maven PATH imports ledger_agent, so "
              "PythonBridgeIT would reach real data", flush=True)
        return False
    t0 = time.monotonic()
    # Maven's output is never printed: it carries the bridge subprocess's stderr.
    rc, _, _ = _run(["./mvnw", "-q", "-B", "verify"], wd, menv)
    counts, failed, bridge_ran = _webapp_report(wd)
    print(f"{'webapp:':<13}exit {rc}; {counts}  [{time.monotonic() - t0:.0f}s]", flush=True)
    for f in failed[:20]:
        print(f"{'':<13}{f}", flush=True)
    if bridge_ran:
        print(f"{'':<13}PythonBridgeIT RAN in the clean tree (it must skip there)", flush=True)
    ok = ok and rc == 0 and not bridge_ran
    return _jar_repro(wd, menv) and ok


def _jar_repro(wd: Path, menv: dict[str, str]) -> bool:
    """Build the fat jar twice at HEAD's commit time (what repro-check.yml does) and compare."""
    p = subprocess.run(["git", "log", "-1", "--format=%ct"], cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    try:
        ts = datetime.fromtimestamp(int(p.stdout.strip()), timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        print(f"{'jar repro:':<13}NOT RUN (no HEAD commit time)", flush=True)
        return False
    t0 = time.monotonic()
    pkg = ["./mvnw", "-q", "-B", "package", "-DskipITs", f"-Dproject.build.outputTimestamp={ts}"]
    jars: list[dict[str, str]] = []
    for i in range(2):
        if i:
            _run(["./mvnw", "-q", "-B", "clean"], wd, menv)
        rc, _, _ = _run(pkg, wd, menv)       # Maven output is never printed
        found = sorted((wd / "target").glob("ledger-agent-webapp-*.jar"))
        if rc or len(found) != 1:
            print(f"{'jar repro:':<13}FAILED (build {i + 1} exit {rc})", flush=True)
            return False
        with zipfile.ZipFile(found[0]) as z:
            jars.append({n.filename: f"{n.CRC}:{n.date_time}" for n in z.infolist()}
                        | {"": hashlib.sha256(found[0].read_bytes()).hexdigest()})
    if jars[0].pop("") == jars[1].pop(""):
        print(f"{'jar repro:':<13}identical  [{time.monotonic() - t0:.0f}s]", flush=True)
        return True
    n = len({k for k in jars[0].keys() | jars[1].keys() if jars[0].get(k) != jars[1].get(k)})
    print(f"{'jar repro:':<13}DIFFERENT ({n} entries differ)  [{time.monotonic() - t0:.0f}s]",
          flush=True)
    return False


def _release_checks(py: str) -> bool:
    """Local mirror of the release.yml smoke steps plus a clean-checkout run."""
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
    with tempfile.TemporaryDirectory() as d:
        ok &= _clean_tree_checks(Path(d), _find_jdk21())
    return ok


_SOURCE_DIRS = ("ledger_agent/", "scripts/", "tests/", "packaging/", "config/", ".github/")


def _export(ref: str, dest: Path, repo: Path = ROOT) -> bool:
    """Write the files of *ref* (a commit, or "index" for the staged files) to *dest*."""
    dest.mkdir(parents=True, exist_ok=True)
    if ref == "index":
        return subprocess.run(["git", "checkout-index", "-a", f"--prefix={dest.as_posix()}/"],
                              cwd=repo, capture_output=True).returncode == 0
    tar = dest.parent / "export.tar"
    if subprocess.run(["git", "archive", "--format=tar", "-o", str(tar), ref, "--"], cwd=repo,
                      capture_output=True).returncode:
        return False
    with tarfile.open(tar) as t:
        t.extractall(dest, filter="data")  # our own repository's archive
    return True


def _left_out(ref: str, repo: Path = ROOT) -> list[str]:
    """Source files on disk that *ref* lacks or holds in another version."""
    diff = ["git", "diff", "--name-only", "-z"] + ([] if ref == "index" else [ref, "--"])
    out: set[str] = set()
    for cmd in (diff, ["git", "ls-files", "-z", "--others", "--exclude-standard"]):
        p = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, encoding="utf-8")
        out |= {f for f in p.stdout.split("\0") if f.startswith(_SOURCE_DIRS)}
    return sorted(out)


def _missing_workflow_scripts(tree: Path) -> list[str]:
    """Scripts the workflows call that the exported tree does not contain."""
    used: set[str] = set()
    for wf in sorted((tree / ".github" / "workflows").glob("*.yml")):
        used |= set(re.findall(r"(?<![\w./-])(?:\.github/)?scripts/[\w.-]+\.(?:py|sh)\b",
                               wf.read_text(encoding="utf-8")))
    return sorted(f for f in used if not (tree / f).is_file())


def _committed_checks(ref: str) -> bool:
    """X-25: test the commit itself. The --release clean tree also copies untracked files, so
    it passed while commit 335c8fe lacked 24 of them."""
    left = _left_out(ref)
    print(f"{'left out:':<13}{len(left)} source files on disk differ from or are not in {ref}",
          flush=True)
    for f in left[:30]:
        print(f"{'':<13}{f}", flush=True)
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        tree, home = d / "tree", d / "home"
        home.mkdir()
        if not _export(ref, tree):
            print(f"{'export:':<13}FAILED", flush=True)
            return False
        missing = _missing_workflow_scripts(tree)
        print(f"{'workflows:':<13}{len(missing)} called scripts missing", flush=True)
        for f in missing:
            print(f"{'':<13}{f}", flush=True)
        # PYTHONPATH puts the export ahead of the editable install of the working tree.
        env = {"PATH": _SYS_PATH, "HOME": str(home), "PYTHONPATH": str(tree),
               "FI_AUDIT_DISABLED": "1", "PYTHONNOUSERSITE": "1"}
        if "SYSTEMROOT" in os.environ:
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        ok = _step("ruff:", [sys.executable, "-m", "ruff", "check", "."], tree, env)
        ok &= _step("pytest:", [sys.executable, "-m", "pytest", "-q", "-rfE", "-p",
                                "no:cacheprovider"], tree, env)
    return ok and not missing


def _print_int_arch(junit: Path) -> bool:
    """int+arch counts from the single pytest run's junit XML (counts only, no messages)."""
    try:
        root = ET.parse(junit).getroot()
    except (OSError, ET.ParseError):
        print(f"{'int+arch:':<13}no junit XML from the pytest run")
        return False
    passed = skipped = failed = 0
    for tc in root.iter("testcase"):
        if not tc.get("classname", "").startswith(("tests.integration", "tests.architecture")):
            continue
        if tc.find("failure") is not None or tc.find("error") is not None:
            failed += 1
        elif tc.find("skipped") is not None:
            skipped += 1
        else:
            passed += 1
    print(f"{'int+arch:':<13}{passed} passed, {skipped} skipped, {failed} failed (same run)")
    return failed == 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paths", nargs="*", default=[])
    ap.add_argument("--py-min", default=None)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--release", action="store_true",
                    help="also run the release.yml smoke steps (X-14) after the normal checks")
    ap.add_argument("--committed", nargs="?", const="HEAD", default=None, metavar="REF",
                    help="only test what REF (default HEAD, or 'index' = staged) contains")
    a = ap.parse_args()
    if a.committed:
        ok = _committed_checks(a.committed)
        print("RESULT:      " + ("PASS" if ok else "FAIL"))
        return 0 if ok else 1
    py = sys.executable
    ok = True
    t0 = time.monotonic()
    fp_before = _fingerprint()
    print(f"{'fingerprint:':<13}{fp_before}  [{time.monotonic() - t0:.0f}s]", flush=True)
    ok &= _step("ruff:", [py, "-m", "ruff", "check", "."])
    with tempfile.TemporaryDirectory() as jd:
        junit = Path(jd) / "pytest.xml"
        cmd = [py, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider", f"--junitxml={junit}"]
        if a.quick:
            cmd.append("--ignore=tests/integration")
        ok &= _step("pytest:", cmd)
        if not a.quick:
            ok &= _print_int_arch(junit)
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
