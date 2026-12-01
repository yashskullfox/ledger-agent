"""
tests/unit/test_cli_withholding.py  –  card C-15.

``api.import_statements`` reclassifies partner tax payments coded as expense
(5050/5055 + an estimated-tax / IRS keyword) to 3040 right after classification.
The CLI import paths (``commands.cmd_import``, ``quick_scan.cmd_quick_scan``) must
do the same, per affected entity and fiscal year, best-effort:

* a withholding-type row ends at 3040 exactly as ``api.import_statements`` leaves it;
* a keyword-less 5050 row and an ordinary expense row are untouched;
* a failing reclass is logged, never raised, and the import completes;
* re-running is idempotent;
* another entity's withholding-type rows are never touched (ARCH-30).

Synthetic data only: classification is stubbed to a deterministic code by
description; fresh per-test DB; pseudonymous names.
"""
# ruff: noqa: F811  (imported pytest fixtures are re-used as test arguments)
from __future__ import annotations

import pytest

from ledger_agent.core import api
from ledger_agent.core.accounting import withholding
from ledger_agent.core.intelligence import classifier as classifier_mod
from tests.unit.test_cli_transfer_candidates import (  # noqa: F401 — fixtures + helpers
    NAMES,
    PATHS,
    _account,
    _accounts_by_last4,
    _entity,
    _rows,
    _x2_statement,
    cli,
    isolated_config,
)

TAX_DESC = "IRS ESTIMATED TAX PAYMENT"
KEYLESS_DESC = "OFFICE SUPPLIES FIRST CHOICE"
SOFT_DESC = "SOFTWARE SUBSCRIPTION"


def _stmt(account_no: str) -> str:
    return _x2_statement(
        account_no,
        credits=[],
        debits=[("01/10", TAX_DESC, "500.00"), ("01/11", KEYLESS_DESC, "40.00"),
                ("01/12", SOFT_DESC, "20.00")],
    )


STATEMENTS = {"a.pdf": _stmt("111111111111")}  # redaction: allow


@pytest.fixture(autouse=True)
def fake_classifier(monkeypatch):
    """Deterministic codes, persisted like the real classifier does."""
    from ledger_agent.core.database import TransactionRepo

    def _classify(txns, prompt_fn=None, confidence=0.0):
        for t in txns:
            if t.description == TAX_DESC or t.description == KEYLESS_DESC:
                code = "5050"
            else:
                code = "5010"
            t.coa_code = code
            TransactionRepo.update_coa_with_meta(t.id, code, "stub", "test", 1.0)
        return txns, len(txns), 0

    monkeypatch.setattr(classifier_mod, "classify_batch", _classify)


def _codes(account_id: str) -> dict[str, str]:
    return {d: r.coa_code for d, r in _rows(account_id).items()}


def _snapshot():
    from ledger_agent.core.database import get_conn
    with get_conn() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT id, coa_code, is_transfer, is_reconciled FROM transactions ORDER BY id"
        ).fetchall()]


@pytest.mark.parametrize("path_kind", PATHS)
def test_withholding_row_reclassified_others_untouched(cli, path_kind):
    _entity("ent-a")
    cli.run(path_kind, STATEMENTS)
    codes = _codes(_accounts_by_last4()["1111"])
    assert codes[TAX_DESC] == withholding.WITHHOLDING_TARGET_CODE
    assert codes[KEYLESS_DESC] == "5050"  # no keyword: stays expense
    assert codes[SOFT_DESC] == "5010"


@pytest.mark.parametrize("path_kind", PATHS)
def test_parity_with_api_import_statements(cli, tmp_path, monkeypatch, path_kind):
    from ledger_agent.core.parsers import bank_x2_checking  # noqa: F401
    _entity("ent-a")
    cli.run(path_kind, STATEMENTS)
    cli_codes = _codes(_accounts_by_last4()["1111"])

    # Same synthetic rows through api.import_statements on a second account.
    from pathlib import Path

    from ledger_agent.core.parsers.bank_x2_checking import BankX2CheckingParser
    from ledger_agent.core.parsers.base import BaseStatementParser
    from ledger_agent.core.parsers.registry import ParserRegistry
    monkeypatch.setattr(
        ParserRegistry, "detect", classmethod(lambda cls, t: BankX2CheckingParser)
    )
    api_texts = {"api.pdf": _stmt("333333333333")}  # redaction: allow
    folder = tmp_path / "api_stmts"
    folder.mkdir()
    (folder / "api.pdf").write_bytes(b"%PDF-synthetic")
    monkeypatch.setattr(
        BaseStatementParser, "extract_text", staticmethod(lambda p: api_texts[Path(p).name])
    )
    report = api.import_statements(folder)
    assert report.imported == 1
    api_codes = _codes(_accounts_by_last4()["3333"])

    assert api_codes[TAX_DESC] == withholding.WITHHOLDING_TARGET_CODE  # non-vacuous
    assert cli_codes == api_codes


@pytest.mark.parametrize("path_kind", PATHS)
def test_failure_is_logged_not_raised(cli, monkeypatch, path_kind, caplog):
    def _boom(entity_id, year, **kw):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(withholding, "reclassify_partner_withholding", _boom)
    _entity("ent-a")
    with caplog.at_level("WARNING"):
        cli.run(path_kind, STATEMENTS)  # must not raise
    assert "Withholding reclassification skipped" in caplog.text
    acct = _accounts_by_last4()["1111"]
    assert _codes(acct)[TAX_DESC] == "5050"
    from ledger_agent.core.database import ImportRegistry
    assert ImportRegistry.already_imported(acct, "2025-01")


@pytest.mark.parametrize("path_kind", PATHS)
def test_rerun_is_idempotent(cli, path_kind):
    _entity("ent-a")
    cli.run(path_kind, STATEMENTS)
    first = _snapshot()
    cli.run(path_kind, STATEMENTS)  # already imported → skipped / declined
    assert _snapshot() == first
    assert withholding.reclassify_partner_withholding("ent-a", 2025) == 0


@pytest.mark.parametrize("path_kind", PATHS)
def test_other_entity_rows_untouched(cli, path_kind):
    from ledger_agent.core.database import TransactionRepo
    from ledger_agent.core.models import Transaction, TransactionType

    _entity("ent-a")
    _entity("ent-b")
    _account("acct-b", "ent-b", "9999")
    other = Transaction(
        account_id="acct-b", date=__import__("datetime").date(2025, 1, 5),
        description=TAX_DESC, amount=-100, transaction_type=TransactionType.DEBIT,
        statement_period="2025-01", coa_code="5050",
    )
    TransactionRepo.bulk_insert([other])
    cli.entity_name = NAMES["ent-a"]
    cli.run(path_kind, STATEMENTS)

    assert _codes("acct-b")[TAX_DESC] == "5050"  # ent-b untouched
    assert _codes(_accounts_by_last4()["1111"])[TAX_DESC] == "3040"
