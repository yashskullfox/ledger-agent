"""X-18: every third-party module imported by the code, tests or scripts is declared in
requirements.txt or requirements-dev.txt, so a fresh CI venv can collect and run the suite.
Messages list module names only."""
from __future__ import annotations

import ast
import re
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("ledger_agent", "tests", "scripts")
FIRST_PARTY = {
    "ledger_agent", "tests", "scripts", "config", "main", "mcp_server", "adapters", "private",
    "conftest",
}
# Plus any module or package sitting directly in a scanned dir or the repo root (script helpers).
FIRST_PARTY |= {f.stem for d in ("scripts", "tests") for f in (ROOT / d).glob("*.py")}
FIRST_PARTY |= {f.stem for f in ROOT.glob("*.py")}
# import name -> distribution, where packages_distributions() cannot see it (not installed).
IMPORT_TO_DIST = {"yaml": "pyyaml", "dotenv": "python-dotenv", "pytest_mock": "pytest-mock"}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared() -> set[str]:
    out: set[str] = set()
    for fn in ("requirements.txt", "requirements-dev.txt"):
        for line in (ROOT / fn).read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
            if m and not line.lstrip().startswith(("#", "-")):
                out.add(_norm(m.group(1)))
    return out


def _guarded(tree: ast.AST) -> set[int]:
    """ids of import nodes inside a try whose handlers catch ImportError."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            names = {ast.unparse(h.type) if h.type else "" for h in node.handlers}
            if any(n in ("ImportError", "ModuleNotFoundError", "(ImportError, ModuleNotFoundError)",
                         "(ModuleNotFoundError, ImportError)", "") or "ImportError" in n
                   for n in names):
                for stmt in node.body:
                    ids.update(id(n) for n in ast.walk(stmt)
                               if isinstance(n, (ast.Import, ast.ImportFrom)))
    return ids


def _third_party_modules() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for d in SCAN_DIRS:
        for f in (ROOT / d).rglob("*.py"):
            if "__pycache__" in f.parts:
                continue
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
            guarded = _guarded(tree)
            for node in ast.walk(tree):
                if id(node) in guarded:
                    continue
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    mods = [node.module]
                else:
                    continue
                for m in mods:
                    top = m.split(".")[0]
                    if top in sys.stdlib_module_names or top in FIRST_PARTY:
                        continue
                    found.setdefault(top, set()).add(d)
    return found


def test_every_third_party_import_is_declared():
    declared = _declared()
    pkg_dists = metadata.packages_distributions()
    missing = []
    for mod in sorted(_third_party_modules()):
        dists = {_norm(x) for x in pkg_dists.get(mod, [])}
        if mod in IMPORT_TO_DIST:
            dists.add(_norm(IMPORT_TO_DIST[mod]))
        if not dists & declared:
            missing.append(mod)
    assert not missing, f"imported but not declared in requirements*.txt: {missing}"
