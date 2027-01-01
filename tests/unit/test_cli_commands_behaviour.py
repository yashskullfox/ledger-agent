"""
Behaviour tests for the CLI subcommands, legacy commands, prompts and quick scan (card Q-08).

Temp database and temp directories only; prompts and parsers are faked; synthetic data.
"""
from __future__ import annotations

import builtins
import functools
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from ledger_agent.cli import commands, main, prompts, quick_scan
from ledger_agent.core import api
from ledger_agent.core import config as core_config
from ledger_agent.core.database import (
    AccountRepo,
    EntityRepo,
    ImportRegistry,
    SnapshotRepo,
    TransactionRepo,
)
from ledger_agent.core.exceptions import ParserNotFoundError
from ledger_agent.core.intelligence import memory as memory_mod
from ledger_agent.core.models import (
    Account,
    AccountSnapshot,
    AccountType,
    COAEntry,
    COAType,
    Entity,
    ParsedStatement,
    Position,
    StatementType,
    Transaction,
    TransactionType,
)
from ledger_agent.core.parsers.base import BaseStatementParser
from ledger_agent.core.parsers.registry import ParserRegistry
from ledger_agent.core.reports import renderer

FY = 2024
PERIOD = f"{FY}-01"
ACCT = "acct-q08"


@pytest.fixture(autouse=True)
def isolated(db, tmp_path, monkeypatch):
    """Every writable location points inside tmp_path."""
    data = tmp_path / "data dir"
    (data / "exports").mkdir(parents=True)
    monkeypatch.setattr(core_config, "DATA_DIR", data)
    monkeypatch.setattr(core_config, "EXPORTS_DIR", data / "exports")
    for name in ("export_balance_sheet_csv", "export_balance_sheet_excel",
                 "export_balance_sheet_json", "export_transactions_csv"):
        monkeypatch.setattr(renderer, name, functools.partial(
            getattr(renderer, name), out_dir=data / "exports"))
    monkeypatch.setattr(memory_mod, "_memory",
                        memory_mod.ClassificationMemory(tmp_path / "memory.json"))
    monkeypatch.setattr(main, "_load_dotenv_early", lambda: None)
    return data


def _txn(tid, amount, coa="", day=5, desc=None):
    return Transaction(
        id=tid, account_id=ACCT, date=date(FY, 1, day), description=desc or f"synthetic {tid}",
        raw_description=desc or f"synthetic {tid}", amount=Decimal(amount),
        transaction_type=TransactionType.DEBIT if Decimal(amount) < 0 else TransactionType.CREDIT,
        statement_period=PERIOD, coa_code=coa, coa_name="synthetic" if coa else "",
    )


def _seed(entity_id="ent-q08", name="ENTITY_A", txns=True):
    EntityRepo.upsert(Entity(id=entity_id, name=name, entity_type="LLC", state="MO"))
    AccountRepo.upsert(Account(
        id=ACCT, entity_id=entity_id, name="Checking", institution="BANK_X",
        account_type=AccountType.CHECKING, account_number_masked="1111",
    ))
    SnapshotRepo.upsert(AccountSnapshot(
        account_id=ACCT, statement_period=PERIOD, ending_balance=Decimal("1000"),
    ))
    if txns:
        TransactionRepo.bulk_insert([
            _txn("q08-rev", "900", "4000"), _txn("q08-exp", "-100", "5010"),
        ])


def _script(monkeypatch, module, **answers):
    """Replace prompt functions in ``module``; each takes a value or a list of values."""
    for name, value in answers.items():
        queue = list(value) if isinstance(value, list) else None

        def fake(*_a, _q=queue, _v=value, **_k):
            return _q.pop(0) if _q is not None else _v

        monkeypatch.setattr(module, name, fake)


# ── main.py: dispatcher ───────────────────────────────────────────────────────

def _run_app(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["ledger", *argv])
    with pytest.raises(SystemExit) as exc:
        main.app()
    return exc.value.code


@pytest.mark.parametrize("argv,code,text", [
    ([], 0, "financial intelligence CLI"),
    (["--help"], 0, "reconcile"),
    (["--version"], 0, "ledger-agent"),
    (["nonsense"], 1, "Unknown command"),
    (["b", "1999"], 1, "No entities"),
])
def test_dispatch_exit_codes(monkeypatch, capsys, argv, code, text):
    assert _run_app(monkeypatch, *argv) == code
    assert text in capsys.readouterr().out


def test_plain_print_without_rich(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "rich.console", None)
    main._print("plain line", "red")
    assert capsys.readouterr().out == "plain line\n"


# ── main.py: report commands ──────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", ["balance", "tax", "form1065", "k1", "summary", "audit",
                                 "reconcile"])
def test_missing_data_exits_nonzero(cmd, capsys):
    assert main._COMMANDS[cmd][0](["2031"]) == 1
    assert capsys.readouterr().out.strip()


@pytest.mark.parametrize("cmd", ["tax", "summary", "audit"])
def test_no_prompt_error_leaves_stdout_empty(cmd, capsys):
    assert main._COMMANDS[cmd][0](["2031", "--no-prompt"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.strip()


@pytest.mark.parametrize("cmd,args", [
    ("balance", [str(FY)]),
    ("balance", [PERIOD]),  # period alone selects its own year
    ("tax", [str(FY)]),
    ("form1065", [str(FY), "--allow-partial"]),
    ("k1", [str(FY), "--partner", "partner_2", "--allow-partial"]),
    ("k1", [str(FY), "--allow-partial", "--partner"]),
    ("summary", [str(FY)]),
    ("audit", [str(FY)]),
])
def test_report_commands_on_seeded_db(cmd, args, capsys):
    _seed()
    code = main._COMMANDS[cmd][0](args)
    out = capsys.readouterr().out
    assert code in ((0, 1) if cmd == "audit" else (0,)), out
    assert out.strip()


def test_k1_unknown_partner(capsys):
    _seed()
    assert main.cmd_k1([str(FY), "--partner", "nobody", "--allow-partial"]) == 1
    assert "Unknown partner_id" in capsys.readouterr().out


@pytest.mark.parametrize("cmd", ["tax", "summary", "audit"])
def test_no_prompt_prints_only_json(cmd, capsys):
    _seed()
    main._COMMANDS[cmd][0]([str(FY), "--no-prompt"])
    assert isinstance(json.loads(capsys.readouterr().out), dict)


def test_reconcile_clean_and_issues(monkeypatch, capsys):
    result = SimpleNamespace(clean=True, matched=2, unmatched=0,
                             total_transfers=Decimal("10"), issues=[])
    monkeypatch.setattr(api, "reconcile_year", lambda year, persist: result)
    assert main.cmd_reconcile([str(FY), "--persist"]) == 0
    result.clean, result.issues = False, ["synthetic issue"]
    assert main.cmd_reconcile([]) == 1
    assert "synthetic issue" in capsys.readouterr().out


def test_record_payment_success_keeps_stdout_json(capsys):
    _seed()
    args = [str(FY), "--record-payment", "--quarter", "q1", "--amount", "12",
            "--paid-on", f"{FY}-04-01"]
    assert main.cmd_tax([*args, "--no-prompt"]) == 0
    out = capsys.readouterr()
    json.loads(out.out)
    assert "Recorded PTE payment" in out.err
    assert main.cmd_tax(args) == 0
    assert "Recorded PTE payment" in capsys.readouterr().out


@pytest.mark.parametrize("extra,message", [
    ([], "Usage"),
    (["--quarter", "Q1", "--amount"], "Usage"),
    (["--quarter", "Q9", "--amount", "1"], "quarter must be"),
    (["--quarter", "Q1", "--amount", "abc"], "must be a number"),
    (["--quarter", "Q1", "--amount", "1", "--paid-on"], "needs a date"),
])
def test_record_payment_bad_arguments(extra, message, capsys):
    _seed()
    assert main.cmd_tax([str(FY), "--record-payment", *extra]) == 1
    assert message in capsys.readouterr().out.replace("\n", "")


# ── main.py: scan ─────────────────────────────────────────────────────────────

def _report(imported=1, failed=0):
    return api.ImportReport(imported=imported, failed=failed,
                            failed_files=["bad.pdf"] * failed)


@pytest.mark.parametrize("report,args,code", [
    (_report(), [], 0),
    (_report(failed=1), [], 1),
    (_report(), ["--no-prompt"], 0),
    (_report(imported=0), ["--no-prompt"], 2),
    (_report(failed=1), ["--no-prompt"], 0),
])
def test_scan_exit_codes(monkeypatch, capsys, tmp_path, report, args, code):
    monkeypatch.setattr(api, "import_statements", lambda folder, allow_partial: report)
    folder = tmp_path / "my statements"
    folder.mkdir()
    assert main.cmd_scan([str(folder), *args]) == code
    out = capsys.readouterr()
    if "--no-prompt" in args:
        assert json.loads(out.out)["failed"] == report.failed
        assert "Scanning" in out.err
    else:
        assert "Imported" in out.out


def test_scan_default_folder_from_env(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setenv("FI_STATEMENTS_DIR", str(tmp_path))
    monkeypatch.setattr(api, "import_statements",
                        lambda folder, allow_partial: seen.append(folder) or _report())
    assert main.cmd_scan([]) == 0
    assert seen == [tmp_path.resolve()]


# ── commands.py ───────────────────────────────────────────────────────────────

WIZARD = {"name": "ENTITY_A", "entity_type": "LLC", "state": "MO",
          "ein_masked": "", "notes": ""}


def test_setup_creates_then_keeps_entity(monkeypatch):
    _script(monkeypatch, commands, wizard_entity=WIZARD, ask_confirm=False)
    first = commands.cmd_setup()
    assert first.ein_masked is None
    assert commands.cmd_setup().id == first.id
    assert len(EntityRepo.list_all()) == 1


def test_setup_wizard_runs_when_no_entity(monkeypatch):
    _script(monkeypatch, commands, wizard_entity=WIZARD)
    assert commands._get_or_setup_entity().name == "ENTITY_A"


@pytest.mark.parametrize("command", [
    commands.cmd_balance_sheet, commands.cmd_transactions, commands.cmd_mom_summary,
])
def test_commands_without_statements(command, capsys):
    EntityRepo.upsert(Entity(id="e", name="ENTITY_A", entity_type="LLC", state="MO"))
    command()
    out = capsys.readouterr().out
    assert "No " in out


@pytest.mark.parametrize("choice,suffix", [
    ("CSV", ".csv"), ("Excel (.xlsx)", ".xlsx"), ("JSON", ".json"), ("No thanks", None),
])
def test_balance_sheet_export(monkeypatch, isolated, choice, suffix):
    _seed()
    _script(monkeypatch, commands, ask_select=[PERIOD, choice])
    commands.cmd_balance_sheet()
    written = {p.suffix for p in (isolated / "exports").iterdir()}
    assert written == ({suffix} if suffix else set())


def test_transactions_export(monkeypatch, isolated):
    _seed()
    _script(monkeypatch, commands, ask_select=PERIOD, ask_confirm=True)
    commands.cmd_transactions()
    assert [p.suffix for p in (isolated / "exports").iterdir()] == [".csv"]


def test_mom_summary_rich_and_plain(monkeypatch, capsys):
    _seed()
    commands.cmd_mom_summary()
    assert "Total Assets" in capsys.readouterr().out
    monkeypatch.setitem(sys.modules, "rich.table", None)
    commands.cmd_mom_summary()
    assert f"{PERIOD}  Assets:" in capsys.readouterr().out


def test_classify_paths(monkeypatch, capsys):
    commands.cmd_classify()
    assert "No entity" in capsys.readouterr().out
    _seed()
    commands.cmd_classify()
    assert "All transactions are classified" in capsys.readouterr().out
    TransactionRepo.bulk_insert([_txn("q08-unc", "-7", desc="zzz unknown vendor")])
    _script(monkeypatch, commands, prompt_classify=None)
    commands.cmd_classify()
    assert "Classification pass complete" in capsys.readouterr().out


@pytest.mark.parametrize("plain", [False, True])
def test_memory_list_and_delete(monkeypatch, capsys, plain):
    mem = memory_mod.get_memory()
    for rule in mem.list_rules():
        mem.remove_rule(rule["pattern"])
    commands.cmd_memory()
    assert "No rules" in capsys.readouterr().out
    mem.remember("synthetic vendor", "5010", "Software")
    if plain:
        monkeypatch.setitem(sys.modules, "rich.table", None)
    pattern = mem.list_rules()[0]["pattern"]
    _script(monkeypatch, commands, ask_confirm=True, ask_select=pattern)
    commands.cmd_memory()
    assert mem.list_rules() == []


def test_statement_year_and_type_helpers():
    stmt = SimpleNamespace(statement_period="bad", transactions=[_txn("t", "1")])
    assert commands._statement_year(stmt) == FY
    stmt.transactions = []
    assert commands._statement_year(stmt) is None
    assert commands._infer_account_type(StatementType.BANK_SAVINGS) is AccountType.SAVINGS
    assert commands._infer_account_type(StatementType.BROKERAGE) is AccountType.BROKERAGE
    assert commands._infer_account_type(StatementType.CREDIT_CARD) is AccountType.CREDIT_CARD
    assert commands._default_account_name(StatementType.CREDIT_CARD) == "Account"
    assert commands._reclassify_withholding("", FY) == 0


def test_withholding_failure_is_swallowed(monkeypatch):
    from ledger_agent.core.accounting import withholding

    def boom(*_a):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(withholding, "reclassify_partner_withholding", boom)
    assert commands._reclassify_withholding("e", FY) == 0
    monkeypatch.setattr(withholding, "reclassify_partner_withholding", lambda *_a: 2)
    assert commands._reclassify_withholding("e", FY) == 2


# ── import pipeline (commands.cmd_import and quick_scan) ──────────────────────

def _fake_parser(monkeypatch, txns=True, coa=""):
    def parse(self, path):
        return ParsedStatement(
            parser_id="fake", statement_type=StatementType.BANK_CHECKING,
            institution="BANK_X", account_number_masked="1111", statement_period=PERIOD,
            entity_name="ENTITY_A",
            transactions=[_txn("q08-imp", "-9", coa, desc="zzz unknown vendor")] if txns else [],
            positions=[Position(account_id="", statement_period=PERIOD, symbol="TICKER_SEC1",
                                name="synthetic", quantity=Decimal("1"),
                                price_per_unit=Decimal("2"), market_value=Decimal("2"))],
            snapshot=AccountSnapshot(account_id="", statement_period=PERIOD,
                                     ending_balance=Decimal("50")),
        )

    parser = type("FakeParser", (), {"INSTITUTION": "BANK_X", "parse": parse})

    def detect(text):
        if "unknown" in text:
            raise ParserNotFoundError("no parser (synthetic)")
        return parser

    def extract(path):
        if "broken" in Path(path).name:
            raise RuntimeError("synthetic read failure")
        return Path(path).stem

    monkeypatch.setattr(ParserRegistry, "detect_or_raise", detect)
    monkeypatch.setattr(BaseStatementParser, "extract_text", extract)


def _pdf(folder: Path, name="stmt one.pdf") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"synthetic")
    return folder / name


def test_import_missing_file(monkeypatch, capsys, tmp_path):
    _seed()
    monkeypatch.setattr(commands, "STATEMENTS_DIR", tmp_path)
    _script(monkeypatch, commands, prompt_statement_file=None)
    commands.cmd_import()
    commands.cmd_import(str(tmp_path / "nope.pdf"))
    assert capsys.readouterr().out.count("File not found") == 2


def test_import_unknown_parser(monkeypatch, capsys, tmp_path):
    _seed()
    _fake_parser(monkeypatch)
    commands.cmd_import(str(_pdf(tmp_path, "unknown.pdf")))
    assert "no parser" in capsys.readouterr().out


def test_import_new_then_decline_reimport(monkeypatch, capsys, tmp_path):
    EntityRepo.upsert(Entity(id="e", name="ENTITY_A", entity_type="LLC", state="MO"))
    _fake_parser(monkeypatch)
    # A bare file name resolves against the statements directory.
    monkeypatch.setattr(commands, "STATEMENTS_DIR", tmp_path / "st dir")
    _pdf(tmp_path / "st dir")
    monkeypatch.setattr(api, "post_import", lambda ids, years: {
        "e": {"confirmed": 1, "reconciled": 1, "unmatched": 1}})
    _script(monkeypatch, commands, prompt_classify=None, ask_confirm=False)
    commands.cmd_import("stmt one.pdf")
    acct = AccountRepo.find("BANK_X", "1111")
    assert ImportRegistry.already_imported(acct.id, PERIOD)
    assert "Import complete" in capsys.readouterr().out
    commands.cmd_import("stmt one.pdf")
    out = capsys.readouterr().out
    assert "already imported" in out
    assert "Import complete" not in out


def test_import_preclassified(monkeypatch, capsys, tmp_path):
    _seed(txns=False)
    _fake_parser(monkeypatch, coa="5010")
    commands.cmd_import(str(_pdf(tmp_path)))
    assert "pre-classified" in capsys.readouterr().out


# ── quick_scan.py ─────────────────────────────────────────────────────────────

def test_quick_scan_bad_and_empty_folder(capsys, tmp_path):
    _seed()
    quick_scan.cmd_quick_scan(str(tmp_path / "absent"))
    (tmp_path / "empty").mkdir()
    quick_scan.cmd_quick_scan(str(tmp_path / "empty"))
    out = capsys.readouterr().out
    assert "Directory not found" in out
    assert "No PDF files" in out


def test_quick_scan_imports_reports_and_skips(monkeypatch, capsys, tmp_path):
    EntityRepo.upsert(Entity(id="e", name="ENTITY_A", entity_type="LLC", state="MO"))
    _fake_parser(monkeypatch)
    folder = tmp_path / "in box"
    for name in ("good.pdf", "unknown.pdf", "broken.pdf"):
        _pdf(folder, name)
    _script(monkeypatch, prompts, ask_text=str(folder), prompt_classify=None,
            ask_select=[PERIOD, "No thanks", PERIOD, "No thanks"])
    quick_scan.cmd_quick_scan()
    out = capsys.readouterr().out
    assert "Imported: 1" in out
    assert "Failed: 2" in out
    quick_scan.cmd_quick_scan(str(folder))
    assert "Skipped: 1" in capsys.readouterr().out


def test_quick_scan_all_failed_aborts(monkeypatch, capsys, tmp_path):
    _seed()
    _fake_parser(monkeypatch)
    _pdf(tmp_path / "f", "unknown.pdf")
    quick_scan.cmd_quick_scan(str(tmp_path / "f"))
    assert "Aborting" in capsys.readouterr().out


def test_quick_scan_statement_without_transactions(monkeypatch, tmp_path):
    EntityRepo.upsert(Entity(id="e", name="ENTITY_A", entity_type="LLC", state="MO"))
    _fake_parser(monkeypatch, txns=False)
    entity = EntityRepo.list_all()[0]
    assert quick_scan._import_single(_pdf(tmp_path), entity, False, None) is None


@pytest.mark.parametrize("choice,suffix", [
    ("CSV", ".csv"), ("Excel (.xlsx)", ".xlsx"), ("JSON", ".json"),
    ("AI Context JSON (for Claude / GPT / Perplexity)", ".json"),
])
def test_quick_scan_exports(monkeypatch, isolated, choice, suffix):
    _seed()
    _script(monkeypatch, prompts, ask_select=choice)
    quick_scan._offer_exports(EntityRepo.list_all()[0], PERIOD, [PERIOD])
    assert {p.suffix for p in (isolated / "exports").iterdir()} == {suffix}


def test_quick_scan_tax_estimate_without_data(capsys, monkeypatch):
    quick_scan._show_tax_estimate(2031)
    assert "No tax estimate for FY2031" in capsys.readouterr().out

    def boom(year):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(api, "pte_estimate", boom)
    quick_scan._show_tax_estimate(2031)  # best-effort: never raises


# ── prompts.py ────────────────────────────────────────────────────────────────

@pytest.fixture
def typed(monkeypatch):
    """Plain ``input()`` fallback with scripted keystrokes."""
    answers: list[str] = []
    monkeypatch.setattr(prompts, "_Q", False)
    monkeypatch.setattr(builtins, "input", lambda *_a: answers.pop(0))
    return answers


@pytest.mark.parametrize("key,expected", [
    ("1", "a"), ("2", "b"), ("0", "d"), ("-1", "d"), ("3", "d"), ("x", "d"), ("", "d"),
])
def test_select_rejects_out_of_range(typed, key, expected):
    typed.append(key)
    assert prompts.ask_select("pick", ["a", "b"], default="d") == expected


def test_text_and_confirm_fallback(typed):
    typed.extend(["", "value", "", "n", "yes", ""])
    assert prompts.ask_text("q", default="d") == "d"
    assert prompts.ask_autocomplete("q", ["a"]) == "value"
    assert prompts.ask_confirm("q") is True
    assert prompts.ask_confirm("q") is False
    assert prompts.ask_confirm("q", default=False) is True
    assert prompts.ask_confirm("q", default=False) is False


def test_questionary_cancel_returns_default(monkeypatch):
    class Cancelled:
        def __init__(self, *_a, **_k):
            pass

        def ask(self):
            return None

    monkeypatch.setattr(prompts, "_Q", True)
    monkeypatch.setattr(prompts, "questionary", SimpleNamespace(
        text=Cancelled, confirm=Cancelled, select=Cancelled, autocomplete=Cancelled))
    assert prompts.ask_text("q", default="d") == "d"
    assert prompts.ask_autocomplete("q", ["a"], default="d") == "d"
    assert not prompts.ask_confirm("q")
    assert prompts.ask_select("q", ["a"]) is None


@pytest.mark.parametrize("rich", [True, False])
def test_wizard_masks_ein(monkeypatch, capsys, rich):
    monkeypatch.setattr(prompts, "_RICH", rich)
    _script(monkeypatch, prompts, ask_text=["ENTITY_A", "mo", "00-0004321", "note"],
            ask_select="LLC")
    data = prompts.wizard_entity()
    assert data["ein_masked"].endswith("4321")
    assert "0000" not in data["ein_masked"]
    assert data["state"] == "MO"
    assert "0004321" not in capsys.readouterr().out


COA = [
    COAEntry(code="5000", name="Expenses", coa_type=COAType.EXPENSE),
    COAEntry(code="5010", name="Software", coa_type=COAType.EXPENSE, parent_code="5000"),
]


@pytest.mark.parametrize("rich", [True, False])
@pytest.mark.parametrize("choice,expected", [
    ("5010  Software", ("5010", "Software", True)),
    ("[SKIP] – classify later", None),
    ("", None),
    ("9999  nothing", None),
])
def test_prompt_classify(monkeypatch, capsys, rich, choice, expected):
    monkeypatch.setattr(prompts, "_RICH", rich)
    _script(monkeypatch, prompts, ask_autocomplete=choice, ask_confirm=True)
    assert prompts.prompt_classify(_txn("t", "-3"), COA) == expected


def test_prompt_statement_file(monkeypatch, tmp_path):
    _pdf(tmp_path, "a b.pdf")
    _script(monkeypatch, prompts, ask_select="a b.pdf")
    assert Path(prompts.prompt_statement_file(tmp_path)) == tmp_path / "a b.pdf"
    _script(monkeypatch, prompts, ask_select="[ Enter custom path ]", ask_text="  x.pdf ")
    assert prompts.prompt_statement_file(tmp_path) == "x.pdf"
    _script(monkeypatch, prompts, ask_text="  ")
    assert prompts.prompt_statement_file(tmp_path / "none") is None


@pytest.mark.parametrize("rich", [True, False])
def test_print_helpers(monkeypatch, capsys, rich):
    monkeypatch.setattr(prompts, "_RICH", rich)
    for fn in (prompts.print_success, prompts.print_warning,
               prompts.print_error, prompts.print_info):
        fn("message")
    assert capsys.readouterr().out.count("message") == 4


# ── year selection ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("args", [
    ["--amount", "1200"],
    ["--amount", "2025", "--paid-on", "2025-04-01"],
    ["26", "--amount", "2025"],
    ["2024", "2025", "--amount", "1"],
])
def test_record_payment_requires_an_explicit_year(monkeypatch, capsys, args):
    _seed()
    monkeypatch.setattr(api, "record_pte_payment",
                        lambda *a, **k: pytest.fail("payment booked"))
    assert main.cmd_tax(["--record-payment", "--quarter", "Q1", *args]) == 1
    assert "needs one fiscal year" in capsys.readouterr().out


def test_option_values_are_not_positionals():
    args = ["--partner", "2030", "--amount", "2031", "--window", "x", "--paid-on",
            "--no-prompt", "2025", "folder"]
    assert main._positionals(args) == ["2025", "folder"]


@pytest.mark.parametrize("cmd,func", [
    ("balance", "generate_balance_sheet"), ("tax", "pte_estimate"),
    ("form1065", "generate_form_1065"), ("k1", "generate_k1"),
    ("summary", "build_customer_summary"), ("audit", "audit_year"),
    ("reconcile", "reconcile_year"),
])
def test_default_year_is_latest_with_statements(monkeypatch, cmd, func):
    seen = []

    def fake(year, *_a, **_k):
        seen.append(year)
        raise ValueError("stop")

    monkeypatch.setattr(api, func, fake)
    assert main._COMMANDS[cmd][0]([]) == 1
    _seed()
    SnapshotRepo.upsert(AccountSnapshot(
        account_id=ACCT, statement_period="2027-03", ending_balance=Decimal("1")))
    assert main._COMMANDS[cmd][0]([]) == 1
    assert seen == [main._FALLBACK_YEAR, 2027]
