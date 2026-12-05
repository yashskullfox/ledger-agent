"""R-14: statement_locator finds moved PDFs by content (synthetic, no real PDFs)."""
from __future__ import annotations

from pathlib import Path

import pytest

from ledger_agent.core import statement_locator as sl


class _Parser:
    PARSER_ID = "synthetic_parser"

    @classmethod
    def can_parse(cls, text: str) -> bool:
        return text.startswith("SYNTH")


@pytest.fixture(autouse=True)
def _fake(monkeypatch, tmp_path):
    from ledger_agent.core import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("FI_LOCATOR_CACHE", "0")
    sl.clear_cache()
    monkeypatch.setattr(sl, "_extract_text", lambda p: p.read_text(encoding="utf-8"))
    monkeypatch.setattr(
        sl, "_parse_meta",
        lambda cls, p: tuple(p.read_text(encoding="utf-8").splitlines()[1:3]) or None)
    yield
    sl.clear_cache()


def _pdf(root: Path, rel: str, kind: str, period: str, acct: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"{kind}\n{period}\n{acct}\n")
    return p


def test_finds_moved_file_in_month_folders(tmp_path):
    _pdf(tmp_path, "2026-01/a.pdf", "SYNTH", "2026-01", "1111")
    want = _pdf(tmp_path, "2026-02/b.pdf", "SYNTH", "2026-02", "1111")
    _pdf(tmp_path, "2026-02/c.pdf", "OTHER", "2026-02", "1111")
    assert sl.locate(_Parser, "2026-02", "1111", [tmp_path]) == want


def test_never_returns_file_with_different_account(tmp_path):
    _pdf(tmp_path, "m/a.pdf", "SYNTH", "2026-02", "2222")
    assert sl.locate(_Parser, "2026-02", "1111", [tmp_path]) is None


def test_none_when_nothing_matches(tmp_path):
    _pdf(tmp_path, "m/a.pdf", "OTHER", "2026-02", "1111")
    assert sl.locate(_Parser, "2026-02", "1111", [tmp_path]) is None
    assert sl.locate(_Parser, "2026-02", "", [tmp_path]) is None
    assert sl.locate(_Parser, "2026-02", "1111", [tmp_path / "missing"]) is None


def test_prefers_stored_path_when_it_exists(tmp_path):
    stored = _pdf(tmp_path, "old/a.pdf", "SYNTH", "2026-02", "1111")
    _pdf(tmp_path, "new/b.pdf", "SYNTH", "2026-02", "1111")
    assert sl.find_statement(_Parser, "2026-02", "1111", stored, [tmp_path]) == stored


def test_find_statement_falls_back_to_content(tmp_path):
    want = _pdf(tmp_path, "new/b.pdf", "SYNTH", "2026-02", "1111")
    gone = tmp_path / "old" / "a.pdf"
    assert sl.find_statement(_Parser, "2026-02", "1111", gone, [tmp_path]) == want


def test_roots_order(tmp_path, monkeypatch):
    from ledger_agent.core import config

    stmts = tmp_path / "s"
    stmts.mkdir()
    monkeypatch.setattr(config, "STATEMENTS_DIR", stmts)
    folder = tmp_path / "f"
    folder.mkdir()
    extra = tmp_path / "x"
    roots = sl.roots_for(folder / "gone.pdf", [extra])
    assert roots == [folder, stmts, extra]


# ---- X-21: persistent cache -------------------------------------------------

@pytest.fixture
def pcache(monkeypatch, tmp_path):
    from ledger_agent.core import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    cdir = tmp_path / "data" / "cache"
    monkeypatch.setenv("FI_LOCATOR_CACHE", "1")
    calls = {"text": 0, "meta": 0}

    def ext(p):
        calls["text"] += 1
        return p.read_text(encoding="utf-8")

    def meta(cls, p):
        calls["meta"] += 1
        return tuple(p.read_text(encoding="utf-8").splitlines()[1:3]) or None

    monkeypatch.setattr(sl, "_extract_text", ext)
    monkeypatch.setattr(sl, "_parse_meta", meta)
    sl.clear_cache()
    return cdir, calls


def test_second_locate_makes_no_extraction(pcache, tmp_path):
    _cdir, calls = pcache
    root = tmp_path / "s"
    want = _pdf(root, "m/a.pdf", "SYNTH", "2026-02", "ACCT-9999")
    assert sl.locate(_Parser, "2026-02", "ACCT-9999", [root]) == want
    n = dict(calls)
    sl.clear_cache()  # simulate a new process
    assert sl.locate(_Parser, "2026-02", "ACCT-9999", [root]) == want
    assert calls == n


def test_changed_file_invalidates_entry(pcache, tmp_path):
    _cdir, calls = pcache
    root = tmp_path / "s"
    p = _pdf(root, "m/a.pdf", "SYNTH", "2026-02", "1111")
    assert sl.locate(_Parser, "2026-02", "1111", [root]) == p
    p.write_text("SYNTH\n2026-03\n1111\nextra\n", encoding="utf-8")
    sl.clear_cache()
    assert sl.locate(_Parser, "2026-02", "1111", [root]) is None
    assert sl.locate(_Parser, "2026-03", "1111", [root]) == p


def test_cache_file_holds_no_raw_account_or_text(pcache, tmp_path):
    cdir, _calls = pcache
    root = tmp_path / "s"
    _pdf(root, "m/a.pdf", "SYNTH", "2026-02", "RAWACCT12345")
    sl.locate(_Parser, "2026-02", "RAWACCT12345", [root])
    blob = (cdir / "statement_locator.json").read_text(encoding="utf-8")
    assert "RAWACCT12345" not in blob and "12345" not in blob
    assert "SYNTH" not in blob.replace("synthetic_parser", "")
    assert (cdir / "statement_locator.salt").exists()


def test_corrupt_cache_is_ignored_and_rebuilt(pcache, tmp_path):
    cdir, _calls = pcache
    root = tmp_path / "s"
    want = _pdf(root, "m/a.pdf", "SYNTH", "2026-02", "1111")
    sl.locate(_Parser, "2026-02", "1111", [root])
    (cdir / "statement_locator.json").write_text("{not json", encoding="utf-8")
    sl.clear_cache()
    assert sl.locate(_Parser, "2026-02", "1111", [root]) == want
    import json
    assert json.loads((cdir / "statement_locator.json").read_text(encoding="utf-8"))["v"] == 1


def test_opt_out_writes_nothing(pcache, monkeypatch, tmp_path):
    cdir, _calls = pcache
    monkeypatch.setenv("FI_LOCATOR_CACHE", "0")
    root = tmp_path / "s"
    want = _pdf(root, "m/a.pdf", "SYNTH", "2026-02", "1111")
    assert sl.locate(_Parser, "2026-02", "1111", [root]) == want
    assert not cdir.exists()


def test_read_only_override_writes_nothing_and_does_not_leak(pcache, tmp_path):
    default_dir, _calls = pcache
    root = tmp_path / "s"
    want = _pdf(root, "m/a.pdf", "SYNTH", "2026-02", "1111")
    ov = tmp_path / "override"
    ov.mkdir()

    def snap(d):
        return sorted((p.name, p.stat().st_mtime_ns) for p in d.iterdir()) if d.exists() else None

    before = (snap(ov), snap(default_dir), snap(tmp_path / "s"))
    with sl.cache_dir_override(ov, read_only=True):
        assert sl.locate(_Parser, "2026-02", "1111", [root]) == want
    assert (snap(ov), snap(default_dir), snap(tmp_path / "s")) == before
    assert sl._DIR_OVERRIDE is None and sl._READ_ONLY is False
    assert sl._cache_dir() == default_dir


def test_rw_override_is_scoped(pcache, tmp_path):
    default_dir, _calls = pcache
    root = tmp_path / "s"
    _pdf(root, "m/a.pdf", "SYNTH", "2026-02", "1111")
    ov = tmp_path / "override"
    with sl.cache_dir_override(ov):
        sl.locate(_Parser, "2026-02", "1111", [root])
    assert (ov / "statement_locator.json").exists()
    assert not default_dir.exists()
