"""Fail if a release archive (zip, wheel, jar or tar) holds private files (X-23).

Only entry names are read, never contents. One line per hit, ``archive:path:category``;
exit 1 on any hit or on an archive that cannot be read.

    python scripts/check_artifact_contents.py dist-cli/*.tar.gz
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_DIRS = ("private", "data", "statements")
DATA_SUFFIXES = (".pdf", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".xlsx", ".csv")


def entry_names(archive: Path) -> list[str]:
    """Names of every non-directory entry."""
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zf:
            return [i.filename for i in zf.infolist() if not i.is_dir()]
    with tarfile.open(archive) as tf:
        return [m.name for m in tf.getmembers() if not m.isdir()]


def tracked_fixtures(repo: Path) -> frozenset[str]:
    """Tracked files under tests/; empty (nothing is excused) when git cannot say."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "-z", "--", "tests"],
            capture_output=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return frozenset()
    return frozenset(p for p in out.decode("utf-8", "replace").split("\0") if p)


def category(name: str, fixtures: Iterable[str] = ()) -> str | None:
    """Why this entry must not ship, or None."""
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts:
        return None
    lower = [p.lower() for p in parts]
    base = lower[-1]
    for folder in PRIVATE_DIRS:
        if folder in lower:
            # Tracked templates such as private/institutions.example.py are meant to ship.
            if folder == "private" and ".example" in base:
                continue
            return f"{folder}-folder"
    if (base == ".env" or base.startswith(".env.") or base.endswith(".env")) \
            and ".example" not in base:
        return "env-file"
    if base.endswith(DATA_SUFFIXES) and "/".join(parts) not in fixtures:
        return "data-file"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("archives", nargs="+", type=Path)
    parser.add_argument("--repo", type=Path, default=ROOT, help="repo that lists the fixtures")
    args = parser.parse_args(argv)

    fixtures = tracked_fixtures(args.repo)
    failed = False
    for archive in args.archives:
        try:
            names = entry_names(archive)
        except (OSError, tarfile.TarError, zipfile.BadZipFile):
            print(f"{archive.name}:-:unreadable")
            failed = True
            continue
        hits = [(n, c) for n in names if (c := category(n, fixtures))]
        for name, why in hits:
            print(f"{archive.name}:{name}:{why}")
        failed = failed or bool(hits)
        if not hits:
            print(f"{archive.name}: {len(names)} entries, OK")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
