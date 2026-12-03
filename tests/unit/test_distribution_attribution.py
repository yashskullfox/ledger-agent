"""C-17: owner-draw rows tagged with a partner; K-1 distributions use exact attribution."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from ledger_agent.core.intelligence import owner_draws as od
from ledger_agent.core.models import Transaction, TransactionType

_MAP = {"0000": "partner_1", "1111": "partner_2"}


def _draw(desc: str) -> Transaction:
    return Transaction(
        account_id="a", date=date(2024, 12, 1), description=desc, raw_description=desc,
        amount=Decimal("-100.00"), transaction_type=TransactionType.TRANSFER_OUT,
        statement_period="2024-12",
    )


@pytest.fixture
def owners(monkeypatch):
    monkeypatch.setattr(od, "OWNER_DRAW_LAST4", frozenset({"0000", "1111", "2222"}))
    monkeypatch.setattr(od, "PARTNER_BY_LAST4", dict(_MAP))


def test_rule_tags_partner_without_digits(owners):
    t = _draw("Transfer to acct 0000")
    assert od.apply_owner_draw_rule(t) == "draw"
    assert t.coa_code == "3040"
    assert "partner:partner_1" in t.tags
    assert not any("0000" in x for x in t.tags)
    assert od.apply_owner_draw_rule(t) == "draw"  # idempotent
    assert t.tags.count("partner:partner_1") == 1


def test_unmapped_listed_account_not_tagged(owners):
    t = _draw("Transfer to acct 2222")
    assert od.apply_owner_draw_rule(t) == "draw"
    assert od.partner_tag(t) is None


def test_two_partners_in_one_row_not_tagged(owners):
    t = _draw("Transfer to acct 0000 and acct 1111")
    od.apply_owner_draw_rule(t)
    assert od.partner_tag(t) is None


@pytest.mark.parametrize("bad", [None, [], "x", {"12": "partner_1"}, {"0000": ""}, 5])
def test_malformed_map_loader_is_tolerated(monkeypatch, bad):
    import sys
    import types

    mod = types.ModuleType("private.institutions")
    mod.OWNER_DRAW_ACCOUNTS = {"last4": ["0000"], "partner_by_last4": bad}
    monkeypatch.setitem(sys.modules, "private.institutions", mod)
    monkeypatch.setitem(sys.modules, "private", types.ModuleType("private"))
    assert od._load_partner_map() == {}


def test_missing_key_gives_empty_map(monkeypatch):
    import sys
    import types

    mod = types.ModuleType("private.institutions")
    mod.OWNER_DRAW_ACCOUNTS = {"last4": ["0000"]}
    monkeypatch.setitem(sys.modules, "private.institutions", mod)
    monkeypatch.setitem(sys.modules, "private", types.ModuleType("private"))
    assert od._load_partner_map() == {}


def _seed(db, rows):
    from ledger_agent.core.database import (
        AccountRepo,
        EntityRepo,
        SnapshotRepo,
        TransactionRepo,
        init_db,
    )
    from ledger_agent.core.models import Account, AccountSnapshot, AccountType, Entity

    init_db()
    entity = Entity(name="C17 TEST LLC", entity_type="LLC", state="MO")
    EntityRepo.upsert(entity)
    acct = Account(
        entity_id=entity.id, name="Checking", institution="Test Bank",
        account_type=AccountType.CHECKING, account_number_masked="****0001",  # redaction: allow
    )
    AccountRepo.upsert(acct)
    SnapshotRepo.upsert(AccountSnapshot(
        account_id=acct.id, statement_period="2024-12", ending_balance=Decimal("1.00"),
    ))
    TransactionRepo.bulk_insert([
        Transaction(
            account_id=acct.id, date=date(2024, 12, 1 + i), description=f"R{i}",
            raw_description=f"R{i}", amount=Decimal(amt),
            transaction_type=TransactionType.DEBIT, statement_period="2024-12",
            coa_code="3040", coa_name="3040", tags=tags,
        )
        for i, (amt, tags) in enumerate(rows)
    ])


def _split(monkeypatch):
    for k, v in (("FI_PARTNER_1_CAPITAL", "0.6667"), ("FI_PARTNER_1_PL", "0.5"),
                 ("FI_PARTNER_2_CAPITAL", "0.3333"), ("FI_PARTNER_2_PL", "0.5")):
        monkeypatch.setenv(k, v)


def _k1s():
    from ledger_agent.core.api import generate_k1

    return generate_k1(2024, "partner_1", allow_partial=True), generate_k1(2024, "partner_2", allow_partial=True)


def test_attributed(db, monkeypatch):
    _split(monkeypatch)
    _seed(db, [("-100.00", ["partner:partner_2"]), ("-50.01", ["partner:partner_2"]),
               ("-20.00", ["partner:partner_1"])])
    a, b = _k1s()
    assert a.distributions_basis == b.distributions_basis == "attributed"
    assert (a.distributions, b.distributions) == (Decimal("20.00"), Decimal("150.01"))
    assert a.distributions_entity_total == Decimal("170.01")


def test_partially_attributed_sums_tie(db, monkeypatch):
    _split(monkeypatch)
    _seed(db, [("-100.00", ["partner:partner_2"]), ("-33.33", []), ("-0.01", [])])
    a, b = _k1s()
    assert a.distributions_basis == "partially_attributed"
    assert a.distributions + b.distributions == Decimal("133.34") == a.distributions_entity_total
    assert b.distributions >= Decimal("100.00")


def test_unknown_partner_tag_treated_as_untagged(db, monkeypatch):
    _split(monkeypatch)
    _seed(db, [("-10.00", ["partner:partner_9"])])
    a, b = _k1s()
    assert a.distributions_basis == "allocated_by_capital_pct"
    assert a.distributions + b.distributions == Decimal("10.00")


def test_allocated_when_none_tagged(db, monkeypatch):
    _split(monkeypatch)
    _seed(db, [("-100.00", []), ("-0.01", [])])
    a, b = _k1s()
    assert a.distributions_basis == "allocated_by_capital_pct"
    assert a.distributions + b.distributions == Decimal("100.01")


def test_rollforward_helper_matches_k1(db, monkeypatch):
    from ledger_agent.core.api import _allocate_distributions, _build_partners

    _split(monkeypatch)
    _seed(db, [("-100.00", ["partner:partner_1"]), ("-40.00", [])])
    cap = {k: v[1] for k, v in _build_partners().items()}
    out, basis = _allocate_distributions(2024, Decimal("140.00"), cap, True)
    a, b = _k1s()
    assert basis == "partially_attributed"
    assert out == {"partner_1": a.distributions, "partner_2": b.distributions}
    assert sum(out.values()) == Decimal("140.00")
