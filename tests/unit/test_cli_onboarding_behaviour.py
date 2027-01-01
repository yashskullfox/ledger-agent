"""
Behaviour tests for the onboarding wizard (card Q-08).

Temp directories and temp database only; PDF probing and prompts are faked.
"""
from __future__ import annotations

import builtins
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from ledger_agent.cli import commands, onboarding, quick_scan
from ledger_agent.core import api
from ledger_agent.core import config as core_config
from ledger_agent.core.database import AccountRepo, EntityRepo, SnapshotRepo
from ledger_agent.core.exceptions import ParserNotFoundError
from ledger_agent.core.models import Account, AccountSnapshot, AccountType, Entity
from ledger_agent.core.parsers.base import BaseStatementParser
from ledger_agent.core.parsers.registry import ParserRegistry

WINDOW = "2024-01:2024-02"


class _Parser:
    PARSER_ID = "fake"
    INSTITUTION = "BANK_X"


@pytest.fixture
def env(db, tmp_path, monkeypatch):
    """Temp data/statements dirs; PDF text is the file's own content."""
    data, statements = tmp_path / "data dir", tmp_path / "state ments"
    data.mkdir()
    statements.mkdir()
    monkeypatch.setattr(core_config, "DATA_DIR", data)
    monkeypatch.setattr(core_config, "STATEMENTS_DIR", statements)
    for name in ("FI_STATEMENTS_DIR", "FI_STATEMENT_GLOB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(BaseStatementParser, "extract_text",
                        lambda p: Path(p).read_text(encoding="utf-8"))
    monkeypatch.setattr(ParserRegistry, "detect",
                        lambda text: None if "unknown" in text else _Parser)
    EntityRepo.upsert(Entity(id="e", name="ENTITY_A", entity_type="LLC", state="MO"))
    return data, statements


def _pdf(folder: Path, name: str, month: str = "01") -> Path:
    path = folder / name
    path.write_text(f"Account ****1234 date {month}/15/2024", encoding="utf-8")  # redaction: allow
    return path


@pytest.fixture
def imports(monkeypatch):
    """Record calls to the per-file import instead of running it."""
    calls: list[tuple[str, object]] = []

    def fake(pdf_path, entity, force, prompt_classify_fn):
        calls.append((pdf_path.name, prompt_classify_fn))

    monkeypatch.setattr(quick_scan, "_import_single", fake)
    return calls


def _tty(monkeypatch, value: bool, keys: list[str] | None = None):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: value, raising=False)
    answers = list(keys or [])

    def _input(*_a):
        if not answers:
            raise EOFError
        return answers.pop(0)

    monkeypatch.setattr(builtins, "input", _input)


@pytest.mark.parametrize("months,code", [(("01", "02"), 0), (("01",), 2)])
def test_no_prompt_prints_only_json_and_never_prompts(
        env, imports, monkeypatch, capsys, months, code):
    data, statements = env
    for m in months:
        _pdf(statements, f"s {m}.pdf", m)
    _tty(monkeypatch, True)
    assert onboarding.cmd_onboard(str(statements), WINDOW, no_prompt=True) == code
    out = capsys.readouterr()
    payload = json.loads(out.out)
    assert payload["complete"] is (code == 0)
    assert "Scanning" in out.err
    assert [prompt for _, prompt in imports] == [None] * len(months)


def test_writes_only_cache_and_marker_in_data_dir(env, imports, monkeypatch, tmp_path):
    data, statements = env
    _pdf(statements, "s.pdf")
    _tty(monkeypatch, False)
    before = sorted(p.name for p in statements.iterdir())
    onboarding.cmd_onboard(str(statements), WINDOW)
    assert sorted(p.name for p in data.iterdir()) == [
        ".discovery_cache.json", ".last_statements_dir"]
    assert sorted(p.name for p in statements.iterdir()) == before
    assert onboarding._load_last_dir(data) == statements.resolve()


def test_full_account_number_is_never_echoed(env, imports, monkeypatch, capsys):
    data, statements = env
    number = "9876" * 3 + "5432"  # synthetic, built so no literal number is tracked
    (statements / "s.pdf").write_text(
        f"card {number[:4]} {number[4:8]} {number[8:12]} {number[12:]} 01/15/2024",
        encoding="utf-8")
    _tty(monkeypatch, False)
    onboarding.cmd_onboard(str(statements), WINDOW, no_prompt=True)
    out = capsys.readouterr()
    text = out.out + out.err + (data / ".discovery_cache.json").read_text(encoding="utf-8")
    assert number not in text.replace(" ", "")
    assert json.loads(out.out)["accounts"][0]["last4"] == number[-4:]


def test_missing_folder_is_created_and_empty_returns_2(env, monkeypatch, capsys, tmp_path):
    target = tmp_path / "new dir" / "inner"
    _tty(monkeypatch, True, [""])
    assert onboarding.cmd_onboard(str(target), WINDOW) == 2
    assert target.is_dir()
    assert "No PDF statements found" in capsys.readouterr().out


def test_unrecognised_pdfs_return_2(env, monkeypatch):
    _, statements = env
    (statements / "u.pdf").write_text("unknown", encoding="utf-8")
    _tty(monkeypatch, False)
    assert onboarding.cmd_onboard(str(statements), WINDOW, no_prompt=True) == 2


@pytest.mark.parametrize("raw", ["2024-02:2024-01", "2024-01", "x:2024-01",
                                 "2024-13:2025-01"])
def test_bad_window_raises_value_error(env, raw):
    with pytest.raises(ValueError):
        onboarding.parse_window_arg(raw)


@pytest.mark.parametrize("keys,code,count", [
    (["a"], 0, 1),
    (["?", "s"], 0, 1),
    (["q"], 2, 0),
    ([], 2, 0),  # EOF at the prompt quits
])
def test_interactive_gap_choices(env, imports, monkeypatch, keys, code, count):
    _, statements = env
    _pdf(statements, "s.pdf")
    _tty(monkeypatch, True, keys)
    assert onboarding.cmd_onboard(str(statements), WINDOW) == code
    assert len(imports) == count
    assert all(prompt is not None for _, prompt in imports)


@pytest.mark.parametrize("drop", [True, False])
def test_wait_choice_polls_for_the_missing_month(env, imports, monkeypatch, drop):
    _, statements = env
    _pdf(statements, "s.pdf")
    _tty(monkeypatch, True, ["w"])
    clock = [0.0]

    def sleep(seconds):
        clock[0] += 100
        if drop:
            (statements / "junk.pdf").write_text("unknown", encoding="utf-8")
            _pdf(statements, "other.pdf", "03")
            _pdf(statements, "t.pdf", "02")

    monkeypatch.setattr(onboarding.time, "sleep", sleep)
    monkeypatch.setattr(onboarding.time, "monotonic", lambda: clock[0])
    assert onboarding.cmd_onboard(str(statements), WINDOW) == 0
    assert ("t.pdf" in [n for n, _ in imports]) is drop


def test_ingest_counts_each_outcome(env, monkeypatch, capsys, tmp_path):
    def fake(pdf_path, entity, force, prompt_classify_fn):
        if pdf_path.stem == "dup":
            raise quick_scan._AlreadyImportedSkip()
        if pdf_path.stem == "nop":
            raise ParserNotFoundError("synthetic")
        if pdf_path.stem == "err":
            raise RuntimeError("synthetic")

    monkeypatch.setattr(quick_scan, "_import_single", fake)
    found = [(tmp_path / f"{s}.pdf", {}) for s in ("ok", "dup", "nop", "err")]
    assert onboarding._ingest_discovered(found) == (1, 1, ["nop.pdf", "err.pdf"])
    monkeypatch.setattr(commands, "_get_or_setup_entity", lambda: None)
    assert onboarding._ingest_discovered(found) == (0, 0, [])


def test_show_report_renders_after_ingest(env, imports, monkeypatch, capsys):
    _, statements = env
    AccountRepo.upsert(Account(
        id="a", entity_id="e", name="Checking", institution="BANK_X",
        account_type=AccountType.CHECKING, account_number_masked="1234"))
    SnapshotRepo.upsert(AccountSnapshot(
        account_id="a", statement_period="2024-01", ending_balance=Decimal("10")))
    _pdf(statements, "s.pdf")
    _tty(monkeypatch, True, ["a"])
    assert onboarding.cmd_onboard(str(statements), WINDOW, show_report=True) == 0
    assert "No tax estimate" in capsys.readouterr().out


def test_post_import_report_is_best_effort(env, monkeypatch, capsys):
    onboarding._show_post_import_report()  # entity with no snapshots: no output

    def boom():
        raise RuntimeError("synthetic")

    monkeypatch.setattr(commands, "_get_or_setup_entity", boom)
    onboarding._show_post_import_report()
    monkeypatch.setattr(commands, "_get_or_setup_entity", lambda: None)
    onboarding._show_post_import_report()
    monkeypatch.setattr(api, "pte_estimate", lambda year: object())
    from ledger_agent.core.reports import renderer
    monkeypatch.setattr(renderer, "render_pte_estimate", lambda est: print("estimate"))
    onboarding._show_year_tax_estimate(2024)
    assert "estimate" in capsys.readouterr().out


def test_resolve_folder_fallbacks(env, monkeypatch, tmp_path):
    data, statements = env
    default = tmp_path / "default"
    default.mkdir()
    _tty(monkeypatch, False)
    assert onboarding.resolve_folder(None, data, default) == default
    _pdf(default, "s.pdf")
    assert onboarding.resolve_folder(None, data, default) == default
    empty = tmp_path / "empty"
    _tty(monkeypatch, True, [str(statements)])
    assert onboarding.resolve_folder(None, data, empty) == statements.resolve()
    _tty(monkeypatch, True, [])
    assert onboarding.resolve_folder(None, data, empty) == empty
    onboarding._save_last_dir(data, statements)
    assert onboarding.resolve_folder(None, data, default) == statements


def test_cache_and_marker_tolerate_bad_files(env, tmp_path):
    data, statements = env
    (data / "cache.json").write_text("not json", encoding="utf-8")
    assert onboarding.load_discovery_cache(data / "cache.json") == {}
    onboarding.save_discovery_cache(tmp_path / "absent" / "c.json", {})
    onboarding._save_last_dir(tmp_path / "absent", statements)
    (data / ".last_statements_dir").write_bytes(b"\xff\xfe")
    assert onboarding._load_last_dir(data) is None


def test_probe_caches_failures(env, monkeypatch, tmp_path):
    _, statements = env
    pdf = _pdf(statements, "s.pdf")

    def boom(path):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(BaseStatementParser, "extract_text", boom)
    cache: dict = {}
    assert onboarding.probe_pdf(pdf, cache) is None
    assert onboarding.probe_pdf(pdf, cache) is None
    assert list(cache.values()) == [None]


def test_plain_text_matrix_without_rich(env, monkeypatch, capsys):
    for name in ("rich.console", "rich.table"):
        monkeypatch.setitem(sys.modules, name, None)
    accounts = {"k": {"institution": "BANK_X", "last4": "1234", "parser_id": "fake"}}
    coverage = {("k", "2024-01"): [Path("a"), Path("b")]}
    window = ["2024-01", "2024-02"]
    onboarding.render_coverage_matrix(accounts, coverage, window)
    onboarding._print_summary(onboarding._summary_stats(accounts, coverage, window))
    _tty(monkeypatch, True, ["s"])
    assert onboarding.gap_fill_interactive(accounts, coverage, window, Path("f"), {})
    out = capsys.readouterr().out
    assert "duplicate" in out
    assert "[bold]" not in out


@pytest.mark.parametrize("entities", [0, 2])
def test_non_interactive_without_one_entity_exits_1(
        env, imports, monkeypatch, capsys, entities):
    _, statements = env
    _pdf(statements, "s.pdf")
    rows = [Entity(id=f"e{i}", name=f"ENTITY_{i}", entity_type="LLC", state="MO")
            for i in range(entities)]
    monkeypatch.setattr(EntityRepo, "list_all", lambda: rows)
    for name in ("cmd_setup", "ask_select", "wizard_entity"):
        monkeypatch.setattr(commands, name, lambda *a, **k: pytest.fail("prompted"))
    _tty(monkeypatch, True)
    assert onboarding.cmd_onboard(str(statements), WINDOW, no_prompt=True) == 1
    assert imports == []
    out = capsys.readouterr()
    assert "exactly one entity" in out.err
    json.loads(out.out)


def test_no_prompt_never_asks_for_a_folder(env, monkeypatch):
    monkeypatch.setattr(builtins, "input", lambda *a: pytest.fail("prompted"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    assert onboarding.cmd_onboard(None, WINDOW, no_prompt=True) == 2


@pytest.mark.parametrize("args", [
    ["--window", "2024-02:2024-01"], ["--window", "junk"], ["--window"],
])
def test_root_main_bad_window_exits_1(env, monkeypatch, capsys, args):
    import main as root_main

    monkeypatch.setattr(root_main, "_boot", lambda: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "scan", *args, "--no-prompt"])
    with pytest.raises(SystemExit) as exc:
        root_main.main()
    assert exc.value.code == 1
    assert "window" in capsys.readouterr().err.lower()


def test_root_main_window_value_is_not_the_folder(env, monkeypatch):
    import main as root_main

    seen: dict = {}
    monkeypatch.setattr(root_main, "_boot", lambda: None)
    monkeypatch.setattr(onboarding, "cmd_onboard", lambda **kw: seen.update(kw) or 0)
    monkeypatch.setattr(sys, "argv", ["main.py", "scan", "--window", WINDOW, "dir"])
    with pytest.raises(SystemExit):
        root_main.main()
    assert (seen["folder"], seen["window_arg"]) == ("dir", WINDOW)
