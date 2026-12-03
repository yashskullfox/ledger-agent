"""R-10: one post-import hook (confirm transfers -> link PTET -> persist reconcile)."""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from ledger_agent.core import api


def _seed(db):
    from ledger_agent.core.database import AccountRepo, EntityRepo, TransactionRepo
    from ledger_agent.core.models import Account, AccountType, Entity, Transaction, TransactionType

    for e in ("ent-a", "ent-b"):
        EntityRepo.upsert(Entity(id=e, name=f"ENTITY_{e[-1].upper()}", entity_type="LLC",
                                 state="MO"))
        for n in (1, 2):
            AccountRepo.upsert(Account(
                id=f"{e}-{n}", entity_id=e, name="BANK_X", institution="BANK_X",
                account_type=AccountType.CHECKING, account_number_masked=f"acct_****{n}"))
    rows = []
    for e in ("ent-a", "ent-b"):
        for suffix, n, kind, amt in (("out", 1, TransactionType.TRANSFER_OUT, "-50.00"),
                                     ("in", 2, TransactionType.TRANSFER_IN, "50.00")):
            rows.append(Transaction(
                id=f"{e}-{suffix}", account_id=f"{e}-{n}", date=date(2025, 3, 5),
                description="TRANSFER", amount=Decimal(amt), transaction_type=kind,
                statement_period="2025-03", coa_code="9000", coa_name="x", is_transfer=True))
    TransactionRepo.bulk_insert(rows)


def _reconciled():
    from ledger_agent.core.database import get_conn
    with get_conn() as conn:
        return {r[0] for r in conn.execute(
            "SELECT id FROM transactions WHERE is_reconciled=1").fetchall()}


def test_reconcile_persists_only_for_importing_entity(db):
    _seed(db)
    out = api.post_import(["ent-a"], {"ent-a": {2025}})
    assert out["ent-a"]["reconciled"] == 1
    assert _reconciled() == {"ent-a-out", "ent-a-in"}


def test_years_derived_when_not_given(db):
    _seed(db)
    api.post_import(["ent-b"])
    assert _reconciled() == {"ent-b-out", "ent-b-in"}


def test_steps_run_in_order_once_per_entity(db, monkeypatch):
    calls = []
    monkeypatch.setattr(api, "confirm_transfer_candidates",
                        lambda e: calls.append(("confirm", e)) or 0)
    monkeypatch.setattr(api, "link_statement_pte_payments",
                        lambda e: calls.append(("pte", e)) or 0)
    monkeypatch.setattr(api, "reconcile_year",
                        lambda y, persist=False, entity_id=None: calls.append(
                            ("rec", entity_id, y, persist)) or SimpleNamespace(
                                matched=0, unmatched=0))
    api.post_import(["ent-b", "ent-a", "ent-a"], {"ent-a": {2025}, "ent-b": {2024}})
    assert calls == [
        ("confirm", "ent-a"), ("pte", "ent-a"), ("rec", "ent-a", 2025, True),
        ("confirm", "ent-b"), ("pte", "ent-b"), ("rec", "ent-b", 2024, True),
    ]


@pytest.mark.parametrize("failing", ["confirm_transfer_candidates",
                                     "link_statement_pte_payments", "reconcile_year"])
def test_failing_step_does_not_stop_others(db, monkeypatch, caplog, failing):
    calls = []

    def _boom(*a, **k):
        raise RuntimeError("secret-detail")

    def _ok(name):
        def f(*a, **k):
            calls.append(name)
            return SimpleNamespace(matched=0, unmatched=0) if name == "reconcile_year" else 0
        return f

    for name in ("confirm_transfer_candidates", "link_statement_pte_payments",
                 "reconcile_year"):
        monkeypatch.setattr(api, name, _boom if name == failing else _ok(name))
    with caplog.at_level(logging.WARNING):
        api.post_import(["ent-a"], {"ent-a": {2025}})
    assert set(calls) == {"confirm_transfer_candidates", "link_statement_pte_payments",
                          "reconcile_year"} - {failing}
    assert "RuntimeError" in caplog.text and "secret-detail" not in caplog.text


def test_import_statements_calls_hook_once_per_entity(db, tmp_path, monkeypatch):
    from ledger_agent.core.parsers.base import BaseStatementParser
    from ledger_agent.core.parsers.registry import ParserRegistry

    seen = []
    monkeypatch.setattr(api, "post_import", lambda ids, years=None: seen.append(list(ids)))
    monkeypatch.setattr(BaseStatementParser, "extract_text", staticmethod(lambda p: ""))
    monkeypatch.setattr(ParserRegistry, "detect", classmethod(lambda cls, t: None))
    (tmp_path / "a.pdf").write_bytes(b"%PDF")
    api.import_statements(tmp_path, allow_partial=True)
    assert seen == [[]]


def test_cli_paths_call_hook_not_steps():
    import inspect

    from ledger_agent.cli import commands, quick_scan
    for mod in (commands, quick_scan):
        src = inspect.getsource(mod)
        assert "api.post_import(" in src
        assert "confirm_transfer_candidates(" not in src
        assert "mark_reconciled(" not in src


def test_cmd_reconcile_persist_flag(db):
    from ledger_agent.cli import main
    _seed(db)
    main.cmd_reconcile(["2025"])
    assert _reconciled() == set()
    main.cmd_reconcile(["2025", "--persist"])
    assert _reconciled() != set()
