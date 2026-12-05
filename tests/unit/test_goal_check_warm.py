"""X-21: goal_check --warm-locator-cache fills the cache; read-only discovery then re-extracts nothing."""
from __future__ import annotations

import re
import sqlite3

from ledger_agent.core import config
from ledger_agent.core import statement_locator as sl
from ledger_agent.core.parsers.registry import ParserRegistry
from tests.unit.test_goal_check import gc


class _Parser:
    PARSER_ID = "synthetic_warm"

    @classmethod
    def can_parse(cls, text):
        return text.startswith("SYNTH")


def test_warm_fills_meta_for_all_candidates(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("FI_LOCATOR_CACHE", "1")
    root = tmp_path / "pdfs"
    root.mkdir()
    for i, acct in enumerate(("ACCTONE", "ACCTTWO", "ACCTTHREE")):
        (root / f"f{i}.pdf").write_text(f"SYNTH\n2026-0{i + 1}\n{acct}\n", encoding="utf-8")
    (root / "other.pdf").write_text("OTHER\n2026-01\nACCTONE\n", encoding="utf-8")
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE accounts(id INTEGER, account_number_masked TEXT);"
        "CREATE TABLE imported_statements(parser_id TEXT, statement_period TEXT,"
        " source_file TEXT, account_id INTEGER);"
        "INSERT INTO accounts VALUES(1,'ACCTONE');"
        "INSERT INTO imported_statements VALUES('synthetic_warm','2026-01','/gone/x.pdf',1);")
    conn.commit()
    conn.close()
    monkeypatch.setattr(ParserRegistry, "get", classmethod(
        lambda cls, pid: _Parser if pid == "synthetic_warm" else None))
    calls = {"n": 0}

    def ext(p):
        calls["n"] += 1
        return p.read_text(encoding="utf-8")

    monkeypatch.setattr(sl, "_extract_text", ext)
    monkeypatch.setattr(
        sl, "_parse_meta",
        lambda cls, p: tuple(p.read_text(encoding="utf-8").splitlines()[1:3]))
    out = gc._warm_locator_lines(db, (root,))
    assert out == ["locator cache: parsers=1 rows=1 located=1 entries=4 meta_complete=3"]
    assert re.fullmatch(r"[a-z ]+:( [a-z_]+=\d+)+", out[0])
    assert (tmp_path / "data" / "cache" / "statement_locator.json").exists()

    n = calls["n"]
    with sl.cache_dir_override(tmp_path / "data" / "cache", read_only=True):
        assert [p.name for p in sl.candidates(_Parser, [root])] == ["f0.pdf", "f1.pdf", "f2.pdf"]
        assert sl.locate(_Parser, "2026-03", "ACCTTHREE", [root]) == root / "f2.pdf"
    assert calls["n"] == n
    sl.clear_cache()
