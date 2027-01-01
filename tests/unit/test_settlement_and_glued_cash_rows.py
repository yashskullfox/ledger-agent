"""C-30: glued two-column cash tables, settlement of partnerless legs, cash wording.

Synthetic text and amounts only.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from ledger_agent.core.intelligence.settlement import cash_wording_code, settle_unpaired_leg
from ledger_agent.core.models import (
    Account,
    AccountType,
    Entity,
    Transaction,
    TransactionType,
)
from ledger_agent.core.parsers.broker_z import BrokerZParser, _cash_rows

HEAD = "Deposits & Withdrawals Interest Paid\nDate Description Amount Cash Currency Summary\n"


def _amounts(text: str) -> list[str]:
    rows = BrokerZParser()._parse_cash_transactions(text, "2026-03", 2026)
    return [str(t.amount) for t in rows]


def test_neighbour_column_is_not_the_amount():
    text = HEAD + (
        "2026-03-02 Electronic Fund Transfer 100.00 Interest Paid 5.00\n"
        "2026-03-03 Electronic Fund Transfer 200.00 Accrual Reversal -6.00\n"
        "2026-03-04 Electronic Fund Transfer 300.00 Ending Cash Balance 999.00\n"
        "2026-03-05 Electronic Fund Transfer 400.00 Interest\n"
        "Total 1,000.00 Date Description Amount\n"
    )
    assert _amounts(text) == ["100.00", "200.00", "300.00", "400.00"]


def test_zero_in_the_neighbour_column_does_not_drop_the_row():
    text = HEAD + "2026-03-02 Electronic Fund Transfer 100.00 Fees 0.00\nTotal 100.00\n"
    assert _amounts(text) == ["100.00"]


def test_amounts_in_parentheses_belong_to_the_description():
    text = HEAD + (
        "2026-03-02 Adjustment: Deposit Hold (Hold 10.00 of 100.00 Deposit) 10.00\n"
        "2026-03-02 Cancellation (Hold 10.00 of 100.00 Deposit) -10.00\n"
        "2026-03-02 Electronic Fund Transfer 100.00\nTotal 100.00\n"
    )
    assert _amounts(text) == ["10.00", "-10.00", "100.00"]


def test_description_wrapped_around_its_row():
    text = HEAD + (
        "Interest Paid 1.00 Adjustment: Deposit Hold (Hold 10.00 of 100.00\n"
        "2026-03-02 10.00\nDeposit)\n"
        "2026-03-02 Cancellation (Hold 10.00 of 100.00 Deposit) -10.00\nTotal 0.00\n"
    )
    rows = BrokerZParser()._parse_cash_transactions(text, "2026-03", 2026)
    assert [str(t.amount) for t in rows] == ["10.00", "-10.00"]
    assert rows[0].description.startswith("Adjustment: Deposit Hold (")


def test_printed_total_overrules_the_first_amount():
    sec = "2026-03-02 Wire ref 7.00 100.00\n"
    assert _cash_rows(sec, "Total 100.00")[0][2] == Decimal("100.00")
    assert _cash_rows(sec, "Total 7.00")[0][2] == Decimal("7.00")


# ── settlement rules ─────────────────────────────────────────────────────────

def _txn(tid: str, acct: str, amount: str, desc: str, *, day: int = 2, xfer: bool = True):
    out = amount.startswith("-")
    return Transaction(
        id=tid, account_id=acct, date=date(2026, 3, day), description=desc,
        raw_description=desc, amount=Decimal(amount), statement_period="2026-03",
        transaction_type=TransactionType.TRANSFER_OUT if out else TransactionType.TRANSFER_IN,
        coa_code="9000", coa_name="Inter-Account Transfer", is_transfer=xfer,
    )


@pytest.mark.parametrize("amount, desc, code", [
    ("0.12", "Electronic Fund Transfer", "4030"),
    ("-0.12", "Electronic Fund Transfer", "5020"),
    ("-50.00", "ZELLE BUSINESS PAYMENT TO ACME PAYMENT ID 1", "5071"),
    ("-50.00", "Electronic Fund Transfer", None),
    ("50.00", "ZELLE PAYMENT FROM ACME", None),
])
def test_settle_unpaired_leg(amount, desc, code):
    got = settle_unpaired_leg(_txn("t", "a", amount, desc))
    assert (got.code if got else None) == code


@pytest.mark.parametrize("desc, amount, code", [
    ("MOBILE DEPOSIT", 10, "4020"),
    ("Mobile Check Deposit", 10, "4020"),
    ("MOBILE DEPOSIT", -10, None),
    ("Customer Withdrawal", -10, "3040"),
    ("ATM WITHDRAWAL 1ST ST", -10, "3040"),
    ("ATM WITHDRAWAL 1ST ST", 10, None),
    ("Withdrawal", -10, None),
    ("CASH REWARDS REDEMPTION", 10, "5080"),
    ("AUTOMOBILE DEPOSITS", 10, None),
])
def test_cash_wording(desc, amount, code):
    got = cash_wording_code(desc, amount)
    assert (got.code if got else None) == code


@pytest.fixture
def two_accounts(db):
    from ledger_agent.core.database import AccountRepo, EntityRepo

    EntityRepo.upsert(Entity(id="e", name="ENTITY_A", entity_type="LLC", state="MO"))
    for i, kind in (("a1", AccountType.CHECKING), ("a2", AccountType.BROKERAGE)):
        AccountRepo.upsert(Account(id=i, entity_id="e", name=i, institution="Bank X",
                                   account_type=kind, account_number_masked=f"****000{i[1]}"))
    return db


def test_post_import_settles_only_partnerless_legs(two_accounts):
    from ledger_agent.core import api
    from ledger_agent.core.database import TransactionRepo

    for t in (
        _txn("z1", "a1", "-50.00", "ZELLE PAYMENT TO ACME"),
        _txn("z2", "a1", "-70.00", "ZELLE PAYMENT TO SAVINGS"),
        _txn("in", "a2", "70.00", "Electronic Fund Transfer"),
        _txn("m", "a2", "0.11", "Electronic Fund Transfer"),
        _txn("x", "a2", "-90.00", "Electronic Fund Transfer"),
        _txn("own", "a1", "-30.00", "ZELLE PAYMENT TO OWN " + "acct " + "0002"),
    ):
        TransactionRepo.upsert(t) if hasattr(TransactionRepo, "upsert") else \
            TransactionRepo.bulk_insert([t])
    assert api._settle_unpaired_legs(["a1", "a2"]) == 2
    assert api._settle_unpaired_legs(["a1", "a2"]) == 0  # idempotent
    got = {i: TransactionRepo.get_by_id(i) for i in ("z1", "z2", "in", "m", "x", "own")}
    assert {i: t.coa_code for i, t in got.items()} == {
        "z1": "5071", "z2": "9000", "in": "9000", "m": "4030", "x": "9000", "own": "9000"}
    assert not got["z1"].is_transfer and "settled:zelle_payee" in got["z1"].tags


def test_post_import_recodes_transfers_with_listed_owner_accounts(two_accounts, monkeypatch):
    from ledger_agent.core import api
    from ledger_agent.core.database import TransactionRepo
    from ledger_agent.core.intelligence import owner_draws as od

    monkeypatch.setattr(od, "OWNER_DRAW_LAST4", frozenset({"0017"}))
    number = "00-" + "0" * 5 + "1-7"
    for t in (
        _txn("c", "a2", "70.00", f"TRANSFERRED FROM {number}"),
        _txn("d", "a2", "-40.00", f"TRANSFERRED TO {number}"),
        _txn("o", "a2", "-90.00", "Electronic Fund Transfer"),
    ):
        TransactionRepo.upsert(t) if hasattr(TransactionRepo, "upsert") else \
            TransactionRepo.bulk_insert([t])
    assert api._apply_owner_accounts(["a1", "a2"]) == 2
    assert api._apply_owner_accounts(["a1", "a2"]) == 0
    got = {i: TransactionRepo.get_by_id(i) for i in ("c", "d", "o")}
    assert [got[i].coa_code for i in "cdo"] == ["3010", "3040", "9000"]
    assert [got[i].is_transfer for i in "cdo"] == [False, False, True]


# ── payroll wording and memory ───────────────────────────────────────────────

def test_payroll_provider_on_credit_card_is_software(two_accounts):
    from ledger_agent.core.database import AccountRepo, COARepo
    from ledger_agent.core.intelligence.classifier import classify_transaction

    AccountRepo.upsert(Account(id="cc", entity_id="e", name="cc", institution="Bank X",
                               account_type=AccountType.CREDIT_CARD,
                               account_number_masked="*" * 4 + "0003"))
    got = {}
    for acct in ("cc", "a1"):
        t = _txn(acct, acct, "-20.00", "VENDOR PAYROLL", xfer=False)
        t.coa_code, t.transaction_type = "", TransactionType.DEBIT
        got[acct] = classify_transaction(t, COARepo.list_all()).coa_code
    assert got == {"cc": "5010", "a1": "5021"}


@pytest.mark.parametrize("score, code", [(86, "9999"), (100, "5021")])
def test_loose_memory_never_spreads_wages(two_accounts, monkeypatch, score, code):
    from ledger_agent.core.intelligence import classifier as cl

    class Memory:
        def lookup(self, *a, **k):
            return "5021", "Payroll & Wages", False, score

        def remember(self, *a, **k):
            pass

    monkeypatch.setattr(cl, "get_memory", Memory)
    t = _txn("q", "a1", "-20.00", "QWXZ 1", xfer=False)
    t.coa_code, t.transaction_type = "", TransactionType.DEBIT
    assert cl.classify_transaction(t, []).coa_code == code
