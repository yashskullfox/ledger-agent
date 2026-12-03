"""C-06: Form 1065 deduction line breakdown (synthetic data only)."""
from __future__ import annotations

from decimal import Decimal

from ledger_agent.core.accounting import pnl as pnl_mod
from ledger_agent.core.accounting.pnl import (
    DEDUCTION_LINE_MAP,
    DEDUCTION_LINES,
    EXPLICIT_OTHER_CODES,
    LINE_OTHER,
    NON_DEDUCTION_EXPENSE_CODES,
    compute_pnl,
    deduction_lines,
)
from ledger_agent.core.database import _DEFAULT_COA


class _T:
    def __init__(self, code, amount):
        self.coa_code = code
        self.amount = amount
        self.is_transfer = False


def test_lines_sum_exactly_to_deductions():
    txns = [
        _T("5021", "-1000.10"), _T("5021", "50.05"), _T("5055", "-200.33"),
        _T("5090", "-12.07"), _T("5010", "-99.99"), _T("5999", "-0.01"),
        _T("5071", "-300.50"), _T("5061", "-77.00"), _T("5030", "-5.00"),
        _T("5050", "-9.00"), _T("5070", "-4.00"), _T("4000", "500.00"),
        _T("9999", "-1.00"),
    ]
    p = compute_pnl(txns)
    lines, other = deduction_lines(p.by_code)
    assert sum(lines.values(), Decimal("0")) == p.deductions
    assert set(lines) == set(DEDUCTION_LINES)
    assert lines[pnl_mod.LINE_SALARIES] == Decimal("950.05")
    assert lines[pnl_mod.LINE_TAXES] == Decimal("200.33")
    assert lines[pnl_mod.LINE_INTEREST] == Decimal("12.07")
    assert set(other) == {"5010", "5999", "5071"}
    assert sum(other.values(), Decimal("0")) == lines[LINE_OTHER]


def test_every_expense_code_has_a_line_decision():
    codes = {r[0] for r in _DEFAULT_COA if r[2] == "expense"}
    decided = (
        set(DEDUCTION_LINE_MAP) | EXPLICIT_OTHER_CODES | set(NON_DEDUCTION_EXPENSE_CODES)
    )
    missing = sorted(codes - decided)
    assert not missing, f"expense codes without a 1065 line decision: {missing}"


def test_form1065_exposes_lines_additively():
    from ledger_agent.core.api import Form1065

    f = Form1065()
    assert f.deduction_lines == {} and f.other_deductions_detail == {}
