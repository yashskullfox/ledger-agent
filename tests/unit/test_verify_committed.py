"""X-25: verify.py --committed looks at the commit, not at the files on disk."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "verify_script", Path(__file__).resolve().parents[2] / "scripts" / "verify.py")
verify = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=none", *args],
                   cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A commit whose module imports one that is only staged, plus an untracked script."""
    r = tmp_path / "repo"
    for d in ("ledger_agent", "scripts", ".github/workflows"):
        (r / d).mkdir(parents=True)
    (r / "ledger_agent" / "a.py").write_text("import ledger_agent.b\n", encoding="utf-8")
    (r / ".github" / "workflows" / "ci.yml").write_text(
        "run: python scripts/check.py dist/*.zip\n", encoding="utf-8")
    _git(r, "init", "-q")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "x")
    (r / "ledger_agent" / "b.py").write_text("", encoding="utf-8")
    _git(r, "add", "ledger_agent/b.py")
    (r / "scripts" / "check.py").write_text("", encoding="utf-8")
    (r / "notes.md").write_text("", encoding="utf-8")
    return r


def test_head_export_lacks_staged_and_untracked_files(repo: Path, tmp_path: Path) -> None:
    tree = tmp_path / "out" / "tree"
    assert verify._export("HEAD", tree, repo)
    assert (tree / "ledger_agent" / "a.py").is_file()
    assert not (tree / "ledger_agent" / "b.py").exists()
    assert verify._left_out("HEAD", repo) == ["ledger_agent/b.py", "scripts/check.py"]


def test_index_export_has_staged_but_not_untracked_files(repo: Path, tmp_path: Path) -> None:
    tree = tmp_path / "out" / "tree"
    assert verify._export("index", tree, repo)
    assert (tree / "ledger_agent" / "b.py").is_file()
    assert verify._left_out("index", repo) == ["scripts/check.py"]
    assert verify._missing_workflow_scripts(tree) == ["scripts/check.py"]


def test_workflow_script_present_is_not_reported(repo: Path) -> None:
    assert verify._missing_workflow_scripts(repo) == []


def test_unknown_ref_fails(repo: Path, tmp_path: Path) -> None:
    assert not verify._export("no-such-ref", tmp_path / "out" / "tree", repo)
