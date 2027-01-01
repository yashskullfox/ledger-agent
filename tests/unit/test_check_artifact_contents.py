"""X-23: the release content check flags private files by name (synthetic archives only)."""
from __future__ import annotations

import importlib.util
import io
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "check_artifact_contents", ROOT / "scripts" / "check_artifact_contents.py"
)
check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)

CLEAN = [
    "ledger_agent/core/database.py",
    "private/institutions.example.py",
    ".env.example",
    "ledger_agent/core/privacy_allowlist.txt",
]
BAD = {
    "private/institutions.py": "private-folder",
    "./private/pseudonym-map.local.md": "private-folder",
    "prefix/Private/notes.txt": "private-folder",
    "data/db/financials.db": "data-folder",
    "statements/2099/x.txt": "statements-folder",
    ".env": "env-file",
    "k8s/prod.env": "env-file",
    ".env.local": "env-file",
    "a/b.PDF": "data-file",
    "backup.db": "data-file",
    "x.sqlite": "data-file",
    "x.xlsx": "data-file",
    "x.csv": "data-file",
}


def _make(path: Path, names: list[str]) -> Path:
    if path.name.endswith(".tar.gz"):
        with tarfile.open(path, "w:gz") as tf:
            for name in names:
                info = tarfile.TarInfo(name)
                info.size = 1
                tf.addfile(info, io.BytesIO(b"x"))
    else:
        with zipfile.ZipFile(path, "w") as zf:
            for name in names:
                zf.writestr(name, "x")
    return path


@pytest.mark.parametrize("filename", ["a.zip", "a.tar.gz", "a-0.0.0-py3-none-any.whl"])
def test_private_entries_fail_and_clean_ones_pass(tmp_path, capsys, filename):
    assert check.main([str(_make(tmp_path / filename, CLEAN)), "--repo", str(tmp_path)]) == 0
    capsys.readouterr()

    archive = _make(tmp_path / filename, CLEAN + list(BAD))
    assert check.main([str(archive), "--repo", str(tmp_path)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert sorted(lines) == sorted(f"{filename}:{n}:{c}" for n, c in BAD.items())


def test_directory_entries_are_ignored(tmp_path):
    archive = tmp_path / "d.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        info = tarfile.TarInfo("private/")
        info.type = tarfile.DIRTYPE
        tf.addfile(info)
    assert check.main([str(archive)]) == 0


def test_symlink_named_private_is_flagged(tmp_path):
    archive = tmp_path / "l.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        info = tarfile.TarInfo("private")
        info.type = tarfile.SYMTYPE
        info.linkname = "elsewhere"
        tf.addfile(info)
    assert check.main([str(archive)]) == 1


def test_only_tracked_fixtures_are_excused():
    fixtures = {"tests/fixtures/synthetic.csv"}
    assert check.category("tests/fixtures/synthetic.csv", fixtures) is None
    assert check.category("tests/fixtures/other.csv", fixtures) == "data-file"


@pytest.mark.parametrize("make", [False, True])
def test_unreadable_or_missing_archive_fails(tmp_path, make):
    archive = tmp_path / "dist-cli" / "*.tar.gz"  # an unmatched shell glob
    if make:
        archive = tmp_path / "junk.zip"
        archive.write_text("not an archive")
    assert check.main([str(archive)]) == 1
