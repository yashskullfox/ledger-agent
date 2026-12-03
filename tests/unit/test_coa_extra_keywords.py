import json

from ledger_agent.core import database as dbm


def test_seed_has_no_extras_by_default():
    rows = {r[0]: json.loads(r[5]) for r in dbm._seed_rows({})}
    assert rows["1120"] == []
    assert rows["1110"] == ["bought", "purchased"]  # redaction: allow


def test_extras_merged_and_deduped():
    rows = {r[0]: json.loads(r[5]) for r in dbm._seed_rows({"1110": ["ticker_sec1", "bought"]})}  # redaction: allow
    assert rows["1110"] == ["bought", "purchased", "ticker_sec1"]  # redaction: allow


def test_loader_tolerates_missing_name(monkeypatch):
    import sys
    import types
    monkeypatch.setitem(sys.modules, "private.institutions", types.ModuleType("x"))
    assert dbm._coa_extra_keywords() == {}
