"""
tests/unit/test_completeness_gate.py  -  Card Q-05: the completeness gate lives in core.

Year-end outputs (``generate_form_1065`` with no ``through_period``, ``generate_k1``)
refuse an incomplete year with ``IncompleteYearError`` (fixed message) unless
``allow_partial=True``, which computes the figures as before and marks them provisional.
Summary / audit / tax keep working on a partial year.  Synthetic tmp_path DBs only.
"""
from __future__ import annotations

import dataclasses
import json

import pytest

from tests.unit.test_tax_basis_display import FY, _month, _new_db

FIXED = (
    "Fiscal year is not complete: statements missing for some months, "
    "or not matching the books; "
    "pass allow_partial=True for provisional figures"
)


@pytest.fixture
def partial_db(tmp_path, monkeypatch):
    db_file = _new_db(tmp_path, monkeypatch, "q05_partial.db")
    for m in (1, 2, 3):
        _month(db_file, m, "1000", "acct-q01-a")
        _month(db_file, m, "-100", "acct-q01-b", code="5010")
    _month(db_file, 4, "90000", "acct-q01-a")
    return db_file


@pytest.fixture
def full_db(tmp_path, monkeypatch):
    db_file = _new_db(tmp_path, monkeypatch, "q05_full.db")
    for m in range(1, 13):
        _month(db_file, m, "2000", "acct-q01-a")
        _month(db_file, m, "-500", "acct-q01-b", code="5010")
    return db_file


# -- core api ------------------------------------------------------------------

def test_form1065_refuses_incomplete_year(partial_db):
    import ledger_agent.core.api as api

    with pytest.raises(api.IncompleteYearError) as ei:
        api.generate_form_1065(FY)
    assert str(ei.value) == FIXED
    assert isinstance(ei.value, ValueError)


def test_k1_refuses_incomplete_year(partial_db):
    import ledger_agent.core.api as api

    with pytest.raises(api.IncompleteYearError) as ei:
        api.generate_k1(FY, "partner_1")
    assert str(ei.value) == FIXED


def test_allow_partial_computes_and_marks_provisional(partial_db):
    import ledger_agent.core.api as api

    f = api.generate_form_1065(FY, allow_partial=True)
    assert f.provisional is True
    assert f.total_income > 0
    assert api.generate_k1(FY, "partner_1", allow_partial=True).provisional is True


def test_through_period_not_gated(partial_db):
    import ledger_agent.core.api as api

    f = api.generate_form_1065(FY, through_period=f"{FY}-03")
    assert f.provisional is False


def test_full_year_not_refused_and_not_provisional(full_db):
    import ledger_agent.core.api as api

    f = api.generate_form_1065(FY)
    assert f.provisional is False
    assert api.generate_k1(FY, "partner_1").provisional is False
    assert api.generate_form_1065(FY, allow_partial=True).provisional is False


def test_summary_audit_tax_unchanged_on_partial_year(partial_db):
    import ledger_agent.core.api as api

    s = api.build_customer_summary(FY)
    assert s is not None
    assert api.audit_year(FY) is not None
    est = api.pte_estimate(FY)
    assert est.basis == "quarter_to_date"
    assert api.pte_estimate(FY, basis="full_year").basis == "full_year"


def test_import_allow_partial_documented_noop():
    import ledger_agent.core.api as api

    assert "no-op" in (api.import_statements.__doc__ or "")


# -- CLI -----------------------------------------------------------------------

def test_cli_form1065_refuses_exit_1(partial_db, capsys):
    from ledger_agent.cli.main import cmd_form1065

    assert cmd_form1065([str(FY)]) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert FIXED in out


def test_cli_k1_refuses_exit_1(partial_db, capsys):
    from ledger_agent.cli.main import cmd_k1

    assert cmd_k1([str(FY), "--partner", "partner_1"]) == 1
    assert FIXED in " ".join(capsys.readouterr().out.split())


def test_cli_allow_partial_passes_through(partial_db, capsys):
    from ledger_agent.cli.main import cmd_form1065, cmd_k1

    assert cmd_form1065([str(FY), "--allow-partial"]) == 0
    assert "PROVISIONAL" in capsys.readouterr().out
    assert cmd_k1([str(FY), "--allow-partial"]) == 0
    assert "PROVISIONAL" in capsys.readouterr().out


# -- MCP -----------------------------------------------------------------------

def _mcp(name, args):
    from ledger_agent.mcp.server import _dispatch

    return _dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": args}})


@pytest.mark.parametrize("name,extra", [("generate_form_1065", {}),
                                        ("generate_k1", {"partner_id": "partner_1"})])
def test_mcp_refusal_has_fixed_text(partial_db, name, extra):
    resp = _mcp(name, {"fiscal_year": FY, **extra})
    assert resp["result"]["isError"] is True
    assert resp["result"]["content"][0]["text"] == FIXED


@pytest.mark.parametrize("name,extra", [("generate_form_1065", {}),
                                        ("generate_k1", {"partner_id": "partner_1"})])
def test_mcp_allow_partial_provisional(partial_db, name, extra):
    resp = _mcp(name, {"fiscal_year": FY, "allow_partial": True, **extra})
    assert "isError" not in resp["result"]
    assert json.loads(resp["result"]["content"][0]["text"])["provisional"] is True


def test_mcp_schemas_advertise_allow_partial():
    from ledger_agent.mcp.tools import TOOL_SCHEMAS

    by = {t["name"]: t for t in TOOL_SCHEMAS}
    for n in ("generate_form_1065", "generate_k1"):
        prop = by[n]["inputSchema"]["properties"]["allow_partial"]
        assert prop["type"] == "boolean" and prop["default"] is False
        assert "allow_partial" not in by[n]["inputSchema"]["required"]


# -- bridge --------------------------------------------------------------------

def _bridge(capsys, method, params):
    from ledger_agent.bridge.jsonrpc_stdio import _dispatch

    capsys.readouterr()
    _dispatch({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
    return json.loads(capsys.readouterr().out.strip().splitlines()[0])


def test_bridge_refusal_fixed_message(partial_db, capsys):
    resp = _bridge(capsys, "generate_form_1065", {"fiscal_year": FY})
    assert resp["error"]["message"] == FIXED
    resp = _bridge(capsys, "generate_k1", {"fiscal_year": FY, "partner_id": "partner_1"})
    assert resp["error"]["message"] == FIXED


def test_bridge_forwards_allow_partial(partial_db, capsys):
    resp = _bridge(capsys, "generate_form_1065", {"fiscal_year": FY, "allow_partial": True})
    assert "error" not in resp
    assert resp["result"]["provisional"] is True


def test_provisional_field_in_dataclasses():
    import ledger_agent.core.api as api

    for cls in (api.Form1065, api.ScheduleK1):
        assert "provisional" in {f.name for f in dataclasses.fields(cls)}
