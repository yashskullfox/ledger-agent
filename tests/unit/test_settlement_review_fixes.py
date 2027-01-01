"""C-31: defects found by the independent review of C-30.  Synthetic data only."""
from __future__ import annotations

import itertools
from datetime import date, timedelta
from decimal import Decimal

import pytest

from ledger_agent.core import api
from ledger_agent.core.intelligence.reconciler import reconcile
from ledger_agent.core.intelligence.settlement import cash_wording_code, settle_unpaired_leg
from ledger_agent.core.models import (
    Account,
    AccountType,
    Entity,
    Transaction,
    TransactionType,
)
from ledger_agent.core.parsers.broker_z import _cash_rows

IDS = ["a1", "a2"]


def _txn(tid, acct, amount, desc, *, day=date(2026, 3, 31), code="9000", xfer=True, tags=()):
    out = str(amount).startswith("-")
    return Transaction(
        id=tid, account_id=acct, date=day, description=desc, raw_description=desc,
        amount=Decimal(str(amount)), statement_period=f"{day:%Y-%m}", coa_code=code,
        coa_name="x", is_transfer=xfer, tags=list(tags),
        transaction_type=TransactionType.TRANSFER_OUT if out else TransactionType.TRANSFER_IN,
    )


@pytest.fixture
def repo(db):
    from ledger_agent.core.database import AccountRepo, EntityRepo, TransactionRepo

    EntityRepo.upsert(Entity(id="e", name="ENTITY_A", entity_type="LLC", state="MO"))
    for i, kind in (("a1", AccountType.CHECKING), ("a2", AccountType.SAVINGS)):
        AccountRepo.upsert(Account(id=i, entity_id="e", name=i, institution="Bank X",
                                   account_type=kind, account_number_masked="*" * 4 + "000" + i[1]))

    class Repo:
        add = staticmethod(lambda *t: TransactionRepo.bulk_insert(list(t)))
        get = staticmethod(TransactionRepo.get_by_id)
        code = staticmethod(TransactionRepo.update_coa_with_meta)
    return Repo


def _codes(repo, *ids):
    return [(repo.get(i).coa_code, repo.get(i).is_transfer) for i in ids]


@pytest.mark.parametrize("late", [
    {}, {"code": "9999", "xfer": False, "tags": ["transfer_candidate"]},
])
def test_other_side_imported_later_reopens_the_settled_row(repo, late):
    repo.add(_txn("o", "a1", "-500", "ZELLE PAYMENT TO ACME"))
    api.confirm_transfer_candidates("e")
    assert _codes(repo, "o") == [("5071", False)]
    repo.add(_txn("i", "a2", "500", "TRANSFER IN", day=date(2026, 4, 1), **late))
    api.confirm_transfer_candidates("e")
    assert _codes(repo, "o", "i") == [("9000", True), ("9000", True)]
    assert repo.get("o").tags == []


def test_micro_transfer_halves_imported_apart_pair_again(repo):
    repo.add(_txn("i", "a1", "0.50", "Electronic Fund Transfer"))
    api.confirm_transfer_candidates("e")
    repo.add(_txn("o", "a2", "-0.50", "Electronic Fund Transfer", day=date(2026, 4, 1)))
    api.confirm_transfer_candidates("e")
    assert _codes(repo, "i", "o") == [("9000", True), ("9000", True)]


def test_a_persons_correction_stands(repo):
    repo.add(_txn("o", "a1", "-500", "ZELLE PAYMENT TO ACME"))
    api.confirm_transfer_candidates("e")
    repo.code("o", "9000", "Inter-Account Transfer", "", 1.0, is_transfer=True)
    api.confirm_transfer_candidates("e")
    assert _codes(repo, "o") == [("9000", True)]
    repo.code("o", "5010", "Software & Subscriptions", "", 1.0, is_transfer=False)
    repo.add(_txn("i", "a2", "500", "TRANSFER IN"))
    api.confirm_transfer_candidates("e")
    assert _codes(repo, "o") == [("5010", False)]


@pytest.mark.parametrize("code", ["5010", "2010"])
def test_a_specific_code_is_never_overwritten(repo, code):
    repo.add(_txn("o", "a1", "-20", "ZELLE PAYMENT TO ACME", code=code))
    api.confirm_transfer_candidates("e")
    assert repo.get("o").coa_code == code


@pytest.mark.parametrize("desc", [
    "ZELLE PAYMENT TO SAVINGS", "ZELLE PAYMENT TO MY CHECKING", "ZELLE PAYMENT TO ACME 0002",
])
def test_own_account_wording_is_not_a_payee(repo, desc):
    repo.add(_txn("o", "a1", "-20", desc))
    api.confirm_transfer_candidates("e")
    assert _codes(repo, "o") == [("9000", True)]


@pytest.mark.parametrize("desc", [
    "ATM WITHDRAWAL FEE", "CASH WITHDRAWAL SERVICE CHARGE", "CUSTOMER WITHDRAWAL REVERSAL",
])
def test_fee_is_not_a_draw(desc):
    assert cash_wording_code(desc, -3) is None


def test_card_product_name_is_not_a_reward():
    assert cash_wording_code("ONLINE PAYMENT CASH REWARDS CARD", 20) is None


def test_exact_memory_wins_over_cash_wording(repo, monkeypatch):
    from ledger_agent.core.intelligence import classifier as cl

    class Memory:
        score = 100

        def lookup(self, *a, **k):
            return "3010", "Members Capital Contributions", False, self.score

        def remember(self, *a, **k):
            pass

    monkeypatch.setattr(cl, "get_memory", Memory)
    for score, code in ((100, "3010"), (88, "4020")):
        Memory.score = score
        t = _txn("m", "a1", "50", "MOBILE DEPOSIT", code="", xfer=False)
        t.transaction_type = TransactionType.CREDIT
        assert cl.classify_transaction(t, []).coa_code == code


# ── pairing ──────────────────────────────────────────────────────────────────

def test_pairing_ignores_ids_and_input_order():
    """A payee payment gives way to a leg that can only be a transfer."""
    for x, y in (("1", "2"), ("2", "1")):
        legs = [_txn(x, "a1", "-500", "ZELLE PAYMENT TO ACME"),
                _txn(y, "a1", "-500", "ACH DEBIT TRANSFER"), _txn("i", "a2", "500", "CREDIT")]
        for order in itertools.permutations(legs):
            matches, unmatched = reconcile(list(order))
            assert [m.outgoing.description for m in matches] == ["ACH DEBIT TRANSFER"]
            assert [t.description for t in unmatched] == ["ZELLE PAYMENT TO ACME"]


def test_deposit_hold_never_pairs_with_another_account():
    pay = _txn("o", "a1", "-50", "ZELLE PAYMENT TO ACME")
    hold = _txn("h", "a2", "50", "Adjustment: Deposit Hold (Hold 50.00 of 90.00 Deposit)")
    undo = _txn("c", "a2", "-50", "Cancellation (Hold 50.00 of 90.00 Deposit)")
    matches, unmatched = reconcile([pay, hold, undo])
    assert matches == [] and len(unmatched) == 3
    assert settle_unpaired_leg(pay).code == "5071"


def test_many_equal_legs_do_not_exhaust_the_stack():
    day = date(2026, 3, 1)
    outs = [_txn(f"o{n}", "a1", "-5", "T", day=day) for n in range(1201)]
    ins = [_txn(f"i{n}", "a2", "5", "T", day=day + timedelta(days=1)) for n in range(1200)]
    matches, unmatched = reconcile(outs + ins)
    assert (len(matches), len(unmatched)) == (1200, 1)


# ── statement reader ─────────────────────────────────────────────────────────

def _read(sec, total=""):
    return [str(r[2]) for r in _cash_rows(sec, total)]


def test_unclosed_parenthesis_keeps_the_row():
    rows = _cash_rows("2026-03-02 Cancellation (Hold 10.00 of 100.00 -10.00\nDeposit)\n")
    assert [(r[1], str(r[2])) for r in rows] == [
        ("Cancellation (Hold 10.00 of 100.00 Deposit)", "-10.00")]


def test_total_is_matched_row_by_row():
    sec = ("2026-03-02 Wire Deposit ref 7.00 100.00\n"
           "2026-03-03 Electronic Fund Transfer 200.00 Interest 5.00\n")
    assert _read(sec, "Total 300.00") == ["100.00", "200.00"]


def test_rows_that_never_add_up_are_reported_without_values(monkeypatch):
    from ledger_agent.core.parsers import broker_z

    seen = []
    monkeypatch.setattr(broker_z.log, "warning", lambda msg, *a, **k: seen.append((msg, a, k)))
    assert _read("2026-03-02 Electronic Fund Transfer 200.00 Fee 5.00\n", "Total 9.00") == ["200.00"]
    assert len(seen) == 1 and not any(c.isdigit() for c in str(seen))


@pytest.mark.parametrize("desc, code", [
    ("GUSTO SUBSCRIPTION", "5010"), ("ADP FEES", "5010"), ("GUSTO PAYROLL TAX", "5040"),
])
def test_payroll_provider_on_a_card(repo, desc, code):
    from ledger_agent.core.database import AccountRepo, COARepo
    from ledger_agent.core.intelligence.classifier import classify_transaction

    AccountRepo.upsert(Account(id="cc", entity_id="e", name="cc", institution="Bank X",
                               account_type=AccountType.CREDIT_CARD,
                               account_number_masked="*" * 4 + "0009"))
    t = _txn("p", "cc", "-20", desc, code="", xfer=False)
    t.transaction_type = TransactionType.DEBIT
    assert classify_transaction(t, COARepo.list_all()).coa_code == code
