"""C-20: reclassify_existing / scripts/reclassify_existing.py.  Synthetic data only."""
from __future__ import annotations

import hashlib
import importlib.util
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ledger_agent.core import api
from ledger_agent.core.database import (
    AccountRepo,
    EntityRepo,
    TransactionRepo,
)
from ledger_agent.core.intelligence import memory as memory_mod
from ledger_agent.core.models import (
    Account,
    AccountType,
    Entity,
    Transaction,
    TransactionType,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def fresh_memory(tmp_path, monkeypatch):
    mem = memory_mod.ClassificationMemory(tmp_path / "mem.json")
    mem._rules = []
    monkeypatch.setattr(memory_mod, "_memory", mem)


def _tx(acct, desc, amt, day, **kw):
    return Transaction(
        account_id=acct.id, date=date(2025, 3, day), description=desc,
        amount=Decimal(amt), transaction_type=TransactionType.DEBIT if Decimal(amt) < 0
        else TransactionType.CREDIT, statement_period="2025-03", **kw,
    )


@pytest.fixture
def seeded(db):
    ent = Entity(name="ENTITY_A", entity_type="llc", state="XX")
    EntityRepo.upsert(ent)
    a1 = Account(entity_id=ent.id, name="chk", institution="BANK_X",
                 account_type=AccountType.CHECKING, account_number_masked="1111")
    a2 = Account(entity_id=ent.id, name="brk", institution="BROKER_Y",
                 account_type=AccountType.CHECKING, account_number_masked="2222")
    AccountRepo.upsert(a1)
    AccountRepo.upsert(a2)
    stale = _tx(a1, "Adobe subscription", "-50", 1, is_transfer=True,
                coa_code="9000", coa_name="Inter-Account Transfer")
    pair_a = _tx(a1, "Move funds", "-75", 2, is_transfer=True,
                 coa_code="9000", coa_name="Inter-Account Transfer")
    pair_b = _tx(a2, "Move funds", "75", 2, is_transfer=True,
                 coa_code="9000", coa_name="Inter-Account Transfer")
    manual = _tx(a1, "Widget supplier invoice", "-20", 3,
                 coa_code="5100", coa_name="Hand coded")
    TransactionRepo.bulk_insert([stale, pair_a, pair_b, manual])
    # stale row was classified by an older classifier; the manual one has no stamp
    for t in (stale, pair_a, pair_b):
        TransactionRepo.update_coa_with_meta(t.id, t.coa_code, t.coa_name, "0.9", 0.0,
                                             is_transfer=True)
    return db, stale, pair_a, pair_b, manual


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _state(tx_id):
    t = TransactionRepo.get_by_id(tx_id)
    return t.coa_code, t.is_transfer


def test_dry_run_writes_nothing_and_predicts(seeded, tmp_path):
    db, stale, pair_a, pair_b, manual = seeded
    before = _sha(db)
    res = api.reclassify_existing(db_path=db, backup_dir=tmp_path / "bk")
    assert _sha(db) == before
    assert res["applied"] is False and not (tmp_path / "bk").exists()
    assert res["skipped_manual"] == 1
    assert res["kept_confirmed_transfer"] == 2
    assert res["flag_true_to_false"] == 1 and res["changed"] == 1
    assert _state(stale.id) == ("9000", True)


def test_apply_changes_exactly_predicted_rows_and_backs_up(seeded, tmp_path):
    db, stale, pair_a, pair_b, manual = seeded
    res = api.reclassify_existing(db_path=db, apply=True, backup_dir=tmp_path / "bk")
    assert res["backup_created"] and list((tmp_path / "bk").glob("*.db"))
    assert res["changed"] == 1 and res["flag_true_to_false"] == 1
    code, flag = _state(stale.id)
    assert flag is False and code != "9000"
    assert _state(pair_a.id) == ("9000", True) and _state(pair_b.id) == ("9000", True)
    assert _state(manual.id) == ("5100", False)
    again = api.reclassify_existing(db_path=db, backup_dir=tmp_path / "bk")
    assert again["changed"] == 0


def test_year_scope_and_env_restored(seeded, tmp_path, monkeypatch):
    db = seeded[0]
    import os
    env = os.environ["FI_DB_PATH"]
    res = api.reclassify_existing(fiscal_year=2031, db_path=db)
    assert res["candidates"] == 0 and os.environ["FI_DB_PATH"] == env


def test_script_prints_counts_only(seeded, capsys, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "reclassify_existing", ROOT / "scripts" / "reclassify_existing.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["reclassify_existing"] = mod
    spec.loader.exec_module(mod)
    assert mod.main(["--db", str(seeded[0])]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "Widget" not in out and "supplier" not in out
    assert "9000->" in out


def test_classify_batch_default_path_matches_legacy_loop(db, monkeypatch):
    """C-21: the default classify_batch behaviour equals the pre-C-21 persistence loop."""
    from ledger_agent.core.database import COARepo
    from ledger_agent.core.intelligence import classifier as cl

    ent = Entity(name="ENTITY_A", entity_type="llc", state="XX")
    EntityRepo.upsert(ent)
    acct = Account(entity_id=ent.id, name="chk", institution="BANK_X",
                   account_type=AccountType.CHECKING, account_number_masked="1111")
    AccountRepo.upsert(acct)
    descs = ["Widget supplier invoice", "Move funds", "Unknown thing", "Payroll run"]

    def run(legacy: bool):
        txs = [_tx(acct, d, "-10" if legacy else "-11", i + 1) for i, d in enumerate(descs)]
        TransactionRepo.bulk_insert(txs)
        if legacy:
            coa = COARepo.list_all()
            for t in txs:  # the original loop, inlined
                t = cl.classify_transaction(t, coa, None)
                rule = cl.owner_draws.apply_owner_draw_rule(t) if t.coa_code else None
                if t.id and t.coa_code:
                    flag = False if rule == "draw" else (True if t.is_transfer else None)
                    TransactionRepo.update_coa_with_meta(
                        t.id, t.coa_code, t.coa_name, cl.CLASSIFIER_VERSION, 0.0,
                        is_transfer=flag)
                    if rule or cl._TAX_TAGS.intersection(t.tags or []):
                        cl._persist_owner_draw_fields(t)
        else:
            cl.classify_batch(txs)
        out = [TransactionRepo.get_by_id(t.id) for t in txs]
        return [(o.coa_code, o.is_transfer, tuple(o.tags), o.transaction_type) for o in out]

    assert run(legacy=True) == run(legacy=False)


def _seed_one(db, desc, code, name, version="0.9"):
    ent = Entity(name="ENTITY_A", entity_type="llc", state="XX")
    EntityRepo.upsert(ent)
    a1 = Account(entity_id=ent.id, name="chk", institution="BANK_X",
                 account_type=AccountType.CHECKING, account_number_masked="1111")
    AccountRepo.upsert(a1)
    t = _tx(a1, desc, "-30", 4, coa_code=code, coa_name=name)
    TransactionRepo.bulk_insert([t])
    if version:
        TransactionRepo.update_coa_with_meta(t.id, code, name, version, 0.0)
    return t


def test_never_demote_to_review_is_kept_and_counted(db, tmp_path):
    t = _seed_one(db, "zzqx unrecognisable payee 8841", "5040", "Tax payment")
    res = api.reclassify_existing(db_path=db, apply=True, backup_dir=tmp_path / "bk")
    assert res["kept_demote"] == 1 and res["kept_demote_pairs"] == {"5040->9999": 1}
    assert res["changed"] == 0
    assert _state(t.id)[0] == "5040"
    rec = _load_script()
    assert "kept (would demote to review): 1" in rec.format_report(res)


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "reclassify_existing", ROOT / "scripts" / "reclassify_existing.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_report_says_manual_split_unavailable_and_audit_line_in_dry_run(db, tmp_path):
    _seed_one(db, "zzqx unrecognisable payee 8841", "5040", "Tax payment", version=None)
    before = _sha(db)
    res = api.reclassify_existing(fiscal_year=2025, db_path=db)
    assert _sha(db) == before
    assert res["audit_after"] is not None
    out = _load_script().format_report(res)
    assert "skipped split: not available" in out
    assert "audit after: status=" in out and "unmatched_legs=" in out
    assert "skipped (manual / unstamped): 1" in out


def test_allowlist_accepts_new_lines(db):
    spec = importlib.util.spec_from_file_location(
        "goal_check_c22", ROOT / "scripts" / "goal_check.py")
    gc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gc)
    lines = ["kept (would demote to review): 3", "kept-demote 5040->9999: 3",
             "skipped split: not available (schema cannot tell person-coded from "
             + "parser-coded rows)",
             "audit after: status=warn transfer_matching=pass unmatched_legs=8"]
    kept, dropped = gc._allow(lines, gc.RECLASSIFY_ALLOW)
    assert kept == lines and dropped == 0
