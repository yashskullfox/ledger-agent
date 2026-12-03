"""
accounting/pnl.py  –  ONE shared profit-and-loss computation (R-06)
────────────────────────────────────────────────────────────────────
Used by both the balance sheet (net income) and ``generate_form_1065`` so the two
cannot drift.  Every classified, non-transfer transaction is netted by code, so
refunds / reversals (opposite-sign rows on an expense or revenue code) reduce the
same code instead of being dropped.

Buckets (signed amounts as stored: income positive, expense negative):

  revenue          other 4xxx codes (ordinary income)
  stcg             4010 gain + 5070 loss         → Schedule K short-term
  ltcg             4011 gain + 5075 loss         → Schedule K long-term
  dividends        4021
  interest_income  4031, 4040
  cogs             5061 (shown positive = cost; refunds reduce it)
  inv_interest     5030 margin interest → Schedule K 13b (positive = expense)
  equity_draws     5050 federal tax paid for partners → equity draw, not a deduction
  deductions       every other 5xxx (positive = expense; refunds reduce it)

Differences between balance-sheet net income and 1065 book income, BY DESIGN:
  * ``equity_draws`` (5050) are an expense line on the balance sheet but excluded
    from the 1065:  bs_net_income = book_income - equity_draws.
  * Wash-sale disallowance is tax-only; it is added to the 1065 Schedule K lines
    but never touches book income / balance-sheet net income.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

ZERO = Decimal("0")

STCG_GAIN = frozenset({"4010"})
STCG_LOSS = frozenset({"5070"})
DIV_CODES = frozenset({"4021"})
INT_CODES = frozenset({"4031", "4040"})
LTCG_CODES = frozenset({"4011", "5075"})
COGS_CODES = frozenset({"5061"})
SCHED_K_INTEREST = frozenset({"5030"})
EQUITY_DRAW_CODES = frozenset({"5050"})

# C-06: Form 1065 page 1 deduction lines.  Every deduction code lands on exactly one line;
# a code absent from this map goes to line 20 (other deductions) and is listed by code in
# the line-20 detail.  Line 10 (guaranteed payments) is omitted: partners take draws (C-04).
LINE_SALARIES = "9_salaries_wages"
LINE_REPAIRS = "11_repairs_maintenance"
LINE_BAD_DEBTS = "12_bad_debts"
LINE_RENT = "13_rent"
LINE_TAXES = "14_taxes_licenses"
LINE_INTEREST = "15_interest"
LINE_DEPRECIATION = "16c_depreciation"
LINE_RETIREMENT = "18_retirement_plans"
LINE_BENEFITS = "19_employee_benefits"
LINE_OTHER = "20_other_deductions"
DEDUCTION_LINES = (
    LINE_SALARIES, LINE_REPAIRS, LINE_BAD_DEBTS, LINE_RENT, LINE_TAXES, LINE_INTEREST,
    LINE_DEPRECIATION, LINE_RETIREMENT, LINE_BENEFITS, LINE_OTHER,
)
DEDUCTION_LINE_MAP: dict[str, str] = {
    "5021": LINE_SALARIES,
    "5040": LINE_TAXES,
    "5045": LINE_TAXES,
    "5055": LINE_TAXES,
    "5090": LINE_INTEREST,
}
# Expense codes that are NOT 1065 page-1 deductions (handled in other buckets above).
NON_DEDUCTION_EXPENSE_CODES = (
    STCG_LOSS | LTCG_CODES | COGS_CODES | SCHED_K_INTEREST | EQUITY_DRAW_CODES
)
# Expense codes deliberately defaulted to line 20 (decision recorded, not an omission).
EXPLICIT_OTHER_CODES = frozenset(
    {"5000", "5010", "5020", "5031", "5060", "5071", "5080", "5100", "5999"}
)


def deduction_lines(by_code: dict[str, Decimal]) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """Split deductions by 1065 line. Returns (lines, line-20 detail by code).

    Amounts are positive = expense, netted by code exactly as ``compute_pnl`` does, so
    ``sum(lines.values())`` equals ``PnL.deductions``.
    """
    lines = {k: ZERO for k in DEDUCTION_LINES}
    other: dict[str, Decimal] = {}
    for code, amt in by_code.items():
        if not code.startswith("5") or code in NON_DEDUCTION_EXPENSE_CODES:
            continue
        line = DEDUCTION_LINE_MAP.get(code, LINE_OTHER)
        lines[line] += -amt
        if line == LINE_OTHER:
            other[code] = other.get(code, ZERO) - amt
    return lines, dict(sorted(other.items()))


@dataclass
class PnL:
    revenue: Decimal = ZERO
    stcg: Decimal = ZERO
    ltcg: Decimal = ZERO
    dividends: Decimal = ZERO
    interest_income: Decimal = ZERO
    cogs: Decimal = ZERO
    inv_interest: Decimal = ZERO
    equity_draws: Decimal = ZERO
    deductions: Decimal = ZERO
    # Signed net per code (display lines for the balance sheet).
    by_code: dict[str, Decimal] = field(default_factory=dict)

    @property
    def book_income(self) -> Decimal:
        """1065-basis book income: ordinary + Schedule K portfolio items (no wash-sale)."""
        return (
            self.revenue - self.cogs - self.deductions
            + self.stcg + self.ltcg + self.dividends + self.interest_income
            - self.inv_interest
        )

    @property
    def net_income(self) -> Decimal:
        """Balance-sheet net income: book income less equity-draw (5050) expense."""
        return self.book_income - self.equity_draws


def compute_pnl(txns) -> PnL:
    p = PnL()
    for t in txns:
        if t.is_transfer or not t.coa_code:
            continue
        amt = Decimal(str(t.amount))
        code = t.coa_code
        if not code.startswith(("4", "5")):
            continue
        p.by_code[code] = p.by_code.get(code, ZERO) + amt
        if code in STCG_GAIN or code in STCG_LOSS:
            p.stcg += amt
        elif code in DIV_CODES:
            p.dividends += amt
        elif code in INT_CODES:
            p.interest_income += amt
        elif code in LTCG_CODES:
            p.ltcg += amt
        elif code.startswith("4"):
            p.revenue += amt
        elif code in COGS_CODES:
            p.cogs -= amt
        elif code in SCHED_K_INTEREST:
            p.inv_interest -= amt
        elif code in EQUITY_DRAW_CODES:
            p.equity_draws -= amt
        else:
            p.deductions -= amt
    return p
