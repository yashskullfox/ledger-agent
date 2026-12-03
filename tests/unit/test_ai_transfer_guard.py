"""C-16: a remote AI verdict of 9000 / is_transfer needs an own-account cue.

Synthetic data only; a fake backend always answers 9000 (or a non-9000 code with
``is_transfer=True``).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from ledger_agent.core.intelligence import ai_backend
from ledger_agent.core.intelligence import memory as memory_mod
from ledger_agent.core.intelligence.classifier import (
    TRANSFER_CANDIDATE_TAG,
    classify_transaction,
    suggest_classification,
)
from ledger_agent.core.models import Transaction, TransactionType


@pytest.fixture(autouse=True)
def fresh_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(
        memory_mod, "_memory", memory_mod.ClassificationMemory(tmp_path / "mem.json")
    )


@pytest.fixture
def coa(db):
    from ledger_agent.core.database import COARepo
    return COARepo.list_all()


def _fake(code="9000", name="Inter-Account Transfer", xfer=True):
    class _Fake:
        backend_name = "fake"

        def classify_transaction(self, description, amount, context=None):
            return {"coa_code": code, "coa_name": name, "is_transfer": xfer,
                    "confidence": 0.99}

    return _Fake()


def _use(monkeypatch, backend):
    monkeypatch.setattr(ai_backend, "get_backend", lambda: backend)


def _txn(desc, amount="-300", *, tags=(), is_transfer=False):
    amt = Decimal(amount)
    return Transaction(
        account_id="acct-a", date=date(2025, 1, 10), description=desc,
        raw_description=desc, amount=amt,
        transaction_type=TransactionType.CREDIT if amt > 0 else TransactionType.DEBIT,
        statement_period="2025-01", tags=list(tags), is_transfer=is_transfer,
    )


def test_untagged_generic_row_ignores_ai_9000(coa, monkeypatch):
    _use(monkeypatch, _fake())
    t = classify_transaction(_txn("MISC SETTLEMENT ZQX"), coa)
    assert t.coa_code != "9000" and t.is_transfer is False


def test_candidate_ignores_ai_9000(coa, monkeypatch):
    _use(monkeypatch, _fake())
    t = classify_transaction(
        _txn("MISC SETTLEMENT ZQX", tags=[TRANSFER_CANDIDATE_TAG]), coa
    )
    assert t.coa_code != "9000" and t.is_transfer is False


def test_own_account_term_is_9000(coa, monkeypatch):
    _use(monkeypatch, _fake())
    t = classify_transaction(_txn("PAYMENT TO CREDIT CARD"), coa)
    assert t.coa_code == "9000" and t.is_transfer is True


def test_parser_cue_accepts_ai_9000(coa, monkeypatch):
    _use(monkeypatch, _fake())
    t = classify_transaction(_txn("MISC SETTLEMENT ZQX", is_transfer=True), coa)
    assert t.coa_code == "9000" and t.is_transfer is True


def test_non_9000_with_is_transfer_and_no_cue_is_not_transfer(coa, monkeypatch):
    _use(monkeypatch, _fake(code="5071", name="Legal", xfer=True))
    t = classify_transaction(_txn("MISC SETTLEMENT ZQX"), coa)
    assert t.coa_code == "5071" and t.is_transfer is False


def test_suggest_ignores_ai_9000_without_own_term(db, monkeypatch):
    _use(monkeypatch, _fake())
    assert suggest_classification("MISC SETTLEMENT ZQX", -300.0)["coa_code"] != "9000"


def test_suggest_accepts_ai_9000_with_own_term(db, monkeypatch):
    _use(monkeypatch, _fake())
    r = suggest_classification("PAYMENT TO CREDIT CARD", -300.0)
    assert r["coa_code"] == "9000"
