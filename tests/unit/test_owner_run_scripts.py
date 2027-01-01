"""R-01 / C-08 / M-04 owner-run scripts: synthetic data only, stdout leak checks."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import types
from datetime import date
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# Distinctive synthetic values that must never reach stdout/stderr.
DESC = "ZQXLEAKDESC UNIQUE"
AMOUNT_1 = "7777.31"
AMOUNT_2 = "-1234.56"
INST = "BANK_ZQXLEAK"
MASKED = "acct_****4821"  # redaction: allow (synthetic)


def _seed_checking(db_path):
    from ledger_agent.core.database import (
        AccountRepo,
        EntityRepo,
        ImportRegistry,
        SnapshotRepo,
        TransactionRepo,
    )
    from ledger_agent.core.models import (
        Account,
        AccountSnapshot,
        AccountType,
        Entity,
        Transaction,
        TransactionType,
    )

    EntityRepo.upsert(Entity(id="e1", name="ENTITY_A", entity_type="LLC", state="MO"))
    AccountRepo.upsert(Account(
        id="a1", entity_id="e1", name=INST, institution=INST,
        account_type=AccountType.CHECKING, account_number_masked=MASKED))
    # 2026-01 ties; 2026-02 is short by one missed line (diff negative side).
    for period, end in (("2026-01", "8777.31"), ("2026-02", "8000.00")):
        SnapshotRepo.upsert(AccountSnapshot(
            account_id="a1", statement_period=period, ending_balance=Decimal(end),
            beginning_balance=Decimal("1000.00")))
        ImportRegistry.record("x.pdf", "bank_x_checking", "a1", period)
    TransactionRepo.bulk_insert([
        Transaction(account_id="a1", date=date(2026, 1, 5), description=DESC,
                    amount=Decimal(AMOUNT_1), transaction_type=TransactionType.CREDIT,
                    statement_period="2026-01"),
        Transaction(account_id="a1", date=date(2026, 2, 5), description=DESC,
                    amount=Decimal(AMOUNT_2), transaction_type=TransactionType.DEBIT,
                    statement_period="2026-02"),
    ])


def test_tieout_report_output_contract_and_read_only(db, tmp_path, capsys):
    _seed_checking(db)
    before = _sha(db)
    mod = _load("tieout_report")
    export_dir = tmp_path / "exports"
    rc = mod.main(["--year", "2026", "--db", str(db), "--export-dir", str(export_dir)])
    cap = capsys.readouterr()
    assert rc == 0
    assert "checking | 2026-02 | bank_x_checking | 1 |" in cap.out
    assert "breaks=1" in cap.out and "ties=1" in cap.out
    text = cap.out + cap.err
    for leak in (DESC, AMOUNT_1, "1234.56", "7777", INST, "4821", "ENTITY_A", "a1"):
        assert leak not in text, leak
    detail = json.loads((export_dir / "tieout-2026.json").read_text())
    assert detail["breaks"][0]["institution"] == INST  # detail goes to the file only
    assert _sha(db) == before  # DB untouched (read-only)


def test_tieout_report_missing_db(tmp_path, capsys):
    mod = _load("tieout_report")
    assert mod.main(["--year", "2026", "--db", str(tmp_path / "nope.db")]) == 2
    assert "not found" in capsys.readouterr().out


# ── C-08 ──────────────────────────────────────────────────────────────────────

def test_owner_draw_reimport_check_uses_temp_db(db, tmp_path, monkeypatch, capsys):
    from ledger_agent.core import api
    from ledger_agent.core.database import (
        AccountRepo,
        EntityRepo,
        TransactionRepo,
        _resolve_db_path,
    )
    from ledger_agent.core.models import (
        Account,
        AccountType,
        Entity,
        Transaction,
        TransactionType,
    )

    before = _sha(db)
    real_env = os.environ["FI_DB_PATH"]
    seen = {}

    from ledger_agent.core.intelligence import memory as mem_mod

    real_mem = mem_mod.ClassificationMemory(tmp_path / "real_memory.json")
    real_mem.remember("SEED VENDOR ROW", "5010", "Software & Subscriptions", False)
    mem_before = _sha(tmp_path / "real_memory.json")
    monkeypatch.setattr(mem_mod, "_memory", real_mem)

    def fake_import(folder, **kw):
        seen["db"] = _resolve_db_path(None)
        # Import-time classification learns into the memory singleton (C-08 review).
        seen["mem"] = mem_mod.get_memory()
        mem_mod.get_memory().remember(f"LEARNED {DESC}", "5080", "Other Operating Expenses", False)
        EntityRepo.upsert(Entity(id="e9", name="ENTITY_A", entity_type="LLC", state="MO"))
        AccountRepo.upsert(Account(
            id="b9", entity_id="e9", name=INST, institution=INST,
            account_type=AccountType.BROKERAGE, account_number_masked=MASKED))
        rows = []
        for i, (coa, tags, text) in enumerate([
            ("3040", [], f"WIRE OUT {DESC} x9876"),
            ("9000", ["owner_draw_candidate"], f"WIRE OUT {DESC}"),
            ("9000", [], f"WIRE OUT {DESC}"),
        ]):
            rows.append(Transaction(
                id=f"t{i}", account_id="b9", date=date(2026, 3, 1), description=text,
                amount=Decimal("-4321.09"), transaction_type=TransactionType.TRANSFER_OUT,
                statement_period="2026-03", coa_code=coa, tags=tags, is_transfer=coa == "9000"))
        TransactionRepo.bulk_insert(rows)
        return api.ImportReport(imported=1)

    monkeypatch.setattr(api, "import_statements", fake_import)
    folder = tmp_path / "stmts"
    folder.mkdir()
    mod = _load("owner_draw_reimport_check")
    rc = mod.main(["--statements", str(folder)])
    cap = capsys.readouterr()
    assert rc == 0
    assert seen["db"].resolve() != Path(real_env).resolve()
    assert not seen["db"].exists()  # temp DB is deleted on exit
    assert os.environ["FI_DB_PATH"] == real_env
    assert _sha(db) == before
    assert seen["mem"] is not real_mem                      # a temp memory was used
    assert mem_mod._memory is real_mem                      # singleton restored
    assert _sha(tmp_path / "real_memory.json") == mem_before  # real memory file untouched
    assert "outgoing_brokerage_transfers=3" in cap.out
    assert "reference_an_account=2" in cap.out
    assert "matched_owner_draw_list=1" in cap.out
    assert "tagged_owner_draw_candidate=1" in cap.out
    text = cap.out + cap.err
    for leak in (DESC, "4321", "9876", INST, "4821", "ENTITY_A"):
        assert leak not in text, leak


def test_owner_draw_reimport_check_bad_folder(tmp_path, capsys):
    mod = _load("owner_draw_reimport_check")
    assert mod.main(["--statements", str(tmp_path / "missing")]) == 2


# ── M-04 ──────────────────────────────────────────────────────────────────────

SECRET_KEY = "sk-zqxleak-not-real"  # redaction: allow (synthetic)
GOOD = json.dumps({"coa_code": "5010", "coa_name": "Software", "is_transfer": False,
                   "confidence": 0.9, "reason": "ZQXLEAKREASON"})


class _FakeAnthropic:
    def __init__(self, **kw):
        self.messages = types.SimpleNamespace(create=self._create)

    def _create(self, **kw):
        return types.SimpleNamespace(stop_reason="end_turn", content=[
            types.SimpleNamespace(type="text", text=GOOD)])


def _clear_keys(monkeypatch):
    for k in ("FI_OPENAI_API_KEY", "FI_GEMINI_API_KEY", "FI_ANTHROPIC_API_KEY",
              "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)


def test_smoke_skips_missing_sdk_or_key_and_runs_fake_provider(monkeypatch, capsys):
    from ledger_agent.core import config

    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "AI_EGRESS_MODE", "mock")  # script must force redact
    mod = _load("ai_provider_smoke")
    for name in ("openai", "google.generativeai", "google"):
        monkeypatch.setitem(sys.modules, name, None)  # SDK import fails
    anth = types.ModuleType("anthropic")
    anth.Anthropic = _FakeAnthropic
    monkeypatch.setitem(sys.modules, "anthropic", anth)
    monkeypatch.setenv("FI_ANTHROPIC_API_KEY", SECRET_KEY)
    monkeypatch.setenv("FI_OPENAI_API_KEY", SECRET_KEY)  # key but no SDK -> skipped

    rc = mod.main([])
    cap = capsys.readouterr()
    assert rc == 0
    assert "openai: skipped (missing sdk/key)" in cap.out
    assert "gemini: skipped (missing sdk/key)" in cap.out
    assert cap.out.count("anthropic #") == 3
    assert "code=5010 confidence=0.90" in cap.out
    assert config.AI_EGRESS_MODE == "redact"
    text = cap.out + cap.err
    for leak in (SECRET_KEY, "ZQXLEAKREASON", "SYNTHETIC", "19.9"):
        assert leak not in text, leak


def test_smoke_reports_local_fallback_as_error(monkeypatch, capsys):
    _clear_keys(monkeypatch)
    mod = _load("ai_provider_smoke")

    class _Boom(_FakeAnthropic):
        def _create(self, **kw):
            raise RuntimeError("ZQXLEAKBOOM")

    anth = types.ModuleType("anthropic")
    anth.Anthropic = _Boom
    monkeypatch.setitem(sys.modules, "anthropic", anth)
    monkeypatch.setenv("FI_ANTHROPIC_API_KEY", SECRET_KEY)
    rc = mod.main(["--providers", "anthropic"])
    cap = capsys.readouterr()
    assert rc == 1
    assert "fell back to local" in cap.out
    assert "ZQXLEAKBOOM" not in cap.out + cap.err


def test_smoke_ollama_needs_no_key_and_checks_languages(monkeypatch, capsys):
    """M-08: a model on this computer; the reply carries its thinking before the answer."""
    _clear_keys(monkeypatch)
    mod = _load("ai_provider_smoke")
    seen = []

    class _Model:
        def __init__(self, **kw):
            self.chat = types.SimpleNamespace(completions=self)

        def create(self, **kw):
            seen.append(kw)
            text = kw["messages"][-1]["content"]
            code = next((min(c) for _l, d, _a, c in mod.LANGUAGES if d in text), "5010")
            answer = '<think>{"coa_code": "5090"}</think>{"coa_code": "%s", "confidence": 0.9}'
            msg = types.SimpleNamespace(content=answer % code)
            return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])

    sdk = types.ModuleType("openai")
    sdk.OpenAI = _Model
    monkeypatch.setitem(sys.modules, "openai", sdk)
    assert mod.main(["--providers", "ollama", "--languages"]) == 0
    out = capsys.readouterr().out
    # every description reached the model readable: none was masked as a name
    assert "languages: 8 of 8 as expected" in out and "code=5090" not in out
    assert all(kw["max_tokens"] >= 2048 for kw in seen)
