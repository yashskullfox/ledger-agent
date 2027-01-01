"""C-23: coding diagnostic on a synthetic DB."""
from __future__ import annotations

import importlib.util
import logging
import re
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def diag():
    return _load("coding_diag")


ROWS = [  # description, coa_code, is_transfer, statement_period
    ("STATE TAX ZZQMARKER", "3040", 0, "2026-01"),
    ("STATE TAX ZZQMARKER", "3040", 0, "2026-02"),
    ("PTET ZZQMARKER", "9999", 0, "2026-03"),
    ("ZZQMARKER OPAQUE", "5999", 0, "2026-03"),
    ("TRANSFER TO CREDIT CARD ZZQMARKER", "9000", 0, "2026-04"),
    ("TRANSFER TO CREDIT CARD ZZQMARKER", "9000", 1, "2026-04"),
    ("IMPUESTO ESTATAL ZZQMARKER", "", 0, "2026-05"),
    ("STATE TAX ZZQMARKER", "5055", 0, "2025-12"),
]


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "synthetic.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE transactions (description TEXT, coa_code TEXT, "
                 "is_transfer INTEGER, statement_period TEXT)")
    conn.executemany("INSERT INTO transactions VALUES (?,?,?,?)", ROWS)
    conn.commit()
    conn.close()
    return path


def test_counts_per_family_and_code(diag, db_path):
    lines = diag.diagnose(db_path, 2026, ())
    assert lines[0] == "FY2026 coding-diag: rows=7 suspense_rows=3"
    assert "FY2026 coding-diag: family=state_local_taxes code=3040 rows=2" in lines
    assert "FY2026 coding-diag: family=state_local_taxes code=empty rows=1" in lines
    assert "FY2026 coding-diag: family=cue_ptet code=9999 rows=1" in lines
    assert "FY2026 coding-diag: family=inter_account_transfer code=9000 rows=2" in lines
    assert not any("code=5055" in ln for ln in lines)  # other fiscal year


def test_pair_cross_tab(diag, db_path):
    lines = diag.diagnose(db_path, 2026, ())
    assert "FY2026 coding-diag: pair=cue_tax_word__state_local_taxes code=3040 rows=2" in lines


def test_suspense_families(diag, db_path):
    lines = [ln for ln in diag.diagnose(db_path, 2026, ()) if " suspense code=" in ln]
    assert "FY2026 coding-diag: suspense code=9999 family=cue_ptet rows=1" in lines
    assert "FY2026 coding-diag: suspense code=5999 family=none rows=1" in lines
    assert [ln for ln in lines if "code=9000" in ln] == [  # flagged transfer not counted
        "FY2026 coding-diag: suspense code=9000 family=inter_account_transfer rows=1"]


def test_lines_carry_no_description_and_pass_goal_check(diag, db_path):
    lines = diag.diagnose(db_path, 2026, ())
    disabled = logging.root.manager.disable
    try:
        pattern = _load("goal_check")._DIAG_LINE  # import disables logging
    finally:
        logging.disable(disabled)
    assert all(pattern.fullmatch(ln) for ln in lines)
    assert not re.search("zzqmarker|opaque", "\n".join(lines), re.IGNORECASE)
