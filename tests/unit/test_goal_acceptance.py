"""G-06: goal acceptance test on a synthetic company (fiscal year 2025).

Four accounts (two checking, one brokerage, one credit card) go through the real
``api.import_statements`` -> classifier -> ``post_import``.  Only the PDF reading is
faked: the stub parser returns rows shaped as the real parsers emit them.

Hand computation (every figure below comes from these lines, never from program output).

Every month m = 1..12:
  BANK_X   +10000 deposit (4020), -3000 wages (5021), -800 payroll tax (5040),
           -50 software (5010), -15 fee (5020), -1000 to BANK_X2, -150 card payment,
           -2000 to BROKER_Y                         -> net +2985
  BANK_X2  +1000 from BANK_X
  BROKER_Y +2000 from BANK_X
  card     200 software charge (5010), 150 payment received -> owed grows +50
  => 3 transfer pairs a month (36 a year, 18 in Jan-Jun).
Extras:
  BANK_X   Apr -400 PTET (5045), -700 1040-ES (3040); Jun -400 PTET; Dec +1380 deposit
  BANK_X2  Jan +5000 partner_1 in (3010); Feb -600 partner_1 out (3040);
           May -100 partner_2 out (3040); Oct +250 partner_2 in (3010)
  BROKER_Y Mar +500 realised gain (4010); Sep -300 realised loss (5070)
Openings: BANK_X 5000, the rest 0.

                      Jan-Jun                         full year
revenue               60000                           121380
5021 / 5040           18000 / 4800                    36000 / 9600
5010 / 5020 / 5045    1500 / 90 / 800                 3000 / 180 / 800
deductions            25190                           49580
ordinary income       34810                           71800
short-term gain       500                             200
taxable = net income  35310                           72000
PTET, rate 0.05       70620 x 0.05 = 3531 (QTD x2)    3600.00
required to date      3531 / 4 x 2 = 1765.50          3600.00
PTET paid / left      800 / 2731.00                   800 / 2800.00

Balance sheet           30 June                       31 December
BANK_X                  5000+6x2985-1500 = 21410      5000+12x2985-1500+1380 = 40700
BANK_X2                 6000+5000-600-100 = 10300     12000+5000-600-100+250 = 16550
BROKER_Y                12000+500 = 12500             24000+200 = 24200
assets                  44210                         81450
card owed               300                           600
equity                  43910                         80850
check                   5000+35310+5000-1400          5000+72000+5250-1400
"""
from __future__ import annotations

import json
import sys
import types
from datetime import date
from decimal import Decimal

import pytest

from ledger_agent.core import api, privacy
from ledger_agent.core import config as cfg
from ledger_agent.core.accounting import tax_estimator, wash_sale
from ledger_agent.core.database import get_conn
from ledger_agent.core.exceptions import AggregationGap
from ledger_agent.core.intelligence import ai_backend, memory, owner_draws
from ledger_agent.core.intelligence.ai_backend import local_backend
from ledger_agent.core.models import (
    AccountSnapshot,
    ParsedStatement,
    StatementType,
    Transaction,
)
from ledger_agent.core.models import TransactionType as T
from ledger_agent.core.parsers.base import BaseStatementParser
from ledger_agent.core.parsers.registry import ParserRegistry

D = Decimal

FY = 2025
ENTITY = "ENTITY_A HOLDINGS LLC"
PARTNER_1, PARTNER_2 = "Alex Testpartner", "Blair Testholder"
CAND = "transfer_candidate"

ACCOUNTS = {  # key -> (institution, mask, statement type, opening balance)
    "chk": ("BANK_X", "****1111", StatementType.BANK_CHECKING, D(5000)),
    "sav": ("BANK_X2", "****2222", StatementType.BANK_CHECKING, D(0)),
    "brk": ("BROKER_Y", "****3333", StatementType.BROKERAGE, D(0)),
    "card": ("BANK_X4", "****4444", StatementType.CREDIT_CARD, D(0)),
}


def _t(month, day, desc, amount, kind=None, transfer=False, tags=()):
    amt = D(amount)
    return Transaction(
        account_id="", date=date(FY, month, day), description=desc, raw_description=desc,
        amount=amt, transaction_type=kind or (T.DEBIT if amt < 0 else T.CREDIT),
        statement_period=f"{FY}-{month:02d}", is_transfer=transfer, tags=list(tags),
        coa_code="9000" if transfer else "",
    )


def _rows(m: int) -> dict[str, list[Transaction]]:
    es = m % 2 == 0  # even months use Spanish wording
    chk = [
        _t(m, 2, "CUSTOMER DEPOSIT PAGO DE CLIENTE" if es else "CUSTOMER DEPOSIT", 10000),
        _t(m, 3, "NOMINA EMPLEADOS" if es else "ADP PAYROLL SALARY", -3000),
        _t(m, 4, "IRS EFTPS NOMINA" if es else "IRS USATAXPYMT PAYROLL 941", -800),
        _t(m, 5, "SUSCRIPCION SOFTWARE" if es else "QUICKBOOKS SUBSCRIPTION", -50),
        _t(m, 6, "COMISION BANCARIA" if es else "MONTHLY SERVICE FEE", -15),
        _t(m, 10, "ONLINE TRANSFER TO SAVINGS", -1000, T.TRANSFER_OUT, tags=[CAND]),
        # a card payoff has no rail word: Bank X emits it as a plain, unflagged debit
        _t(m, 12, "PAYMENT TO CREDIT CARD", -150),
        _t(m, 15, "ACH TRANSFER TO BROKER_Y", -2000, T.TRANSFER_OUT, tags=[CAND]),
    ]
    sav = [_t(m, 10, "ONLINE TRANSFER FROM CHECKING", 1000, T.TRANSFER_IN, tags=[CAND])]
    brk = [_t(m, 15, "EFT FUNDS RECEIVED", 2000, T.TRANSFER_IN, transfer=True)]
    card = [
        _t(m, 8, "SUSCRIPCION ADOBE" if es else "ADOBE CREATIVE CLOUD", -200),
        _t(m, 12, "PAGO RECIBIDO GRACIAS" if es else "PAYMENT THANK YOU", 150,
           T.TRANSFER_IN, transfer=True),
    ]
    if m == 1:
        sav.append(_t(m, 7, "TRANSFER FROM ACCT x7771", 5000, T.TRANSFER_IN, tags=[CAND]))
    if m == 2:
        sav.append(_t(m, 7, "TRANSFER TO ACCT x7771", -600, T.TRANSFER_OUT, tags=[CAND]))
    if m == 3:
        brk.append(_t(m, 20, "REALIZED GAIN TICKER_SEC1", 500))
    if m == 4:
        chk.append(_t(m, 14, "MO DOR PTET PAYMENT", -400))
        chk.append(_t(m, 14, "IRS USATAXPYMT 1040ES ESTIMATED", -700))
    if m == 5:
        sav.append(_t(m, 7, "TRANSFERENCIA A CUENTA x7772", -100, T.TRANSFER_OUT, tags=[CAND]))
    if m == 6:
        chk.append(_t(m, 10, "PAGO IMPUESTO PTE HACIENDA ESTATAL", -400))
    if m == 9:
        brk.append(_t(m, 20, "REALIZED LOSS TICKER_SEC2", -300))
    if m == 10:
        sav.append(_t(m, 7, "DEPOSITO DE SOCIO x7772", 250))
    if m == 12:
        chk.append(_t(m, 20, "CUSTOMER DEPOSIT", 1380))
    return {"chk": chk, "sav": sav, "brk": brk, "card": card}


def _statements(extra: dict[tuple[str, int], list[Transaction]] | None = None):
    """``{(account key, month): ParsedStatement}`` with balances that tie out."""
    out, balance = {}, {k: v[3] for k, v in ACCOUNTS.items()}
    for m in range(1, 13):
        rows = _rows(m)
        for key, (inst, mask, kind, _opening) in ACCOUNTS.items():
            txns = rows[key] + (extra or {}).get((key, m), [])
            start = balance[key]
            moved = sum((t.amount for t in txns), D(0))
            # a card balance is what is owed, so charges (negative) raise it
            end = start - moved if key == "card" else start + moved
            balance[key] = end
            snap = AccountSnapshot(
                account_id="", statement_period=f"{FY}-{m:02d}", ending_balance=end,
                beginning_balance=start,
                gross_asset_value=end if key == "brk" else None,
            )
            out[(key, m)] = ParsedStatement(
                parser_id="synthetic", entity_name=ENTITY, statement_type=kind, institution=inst,
                account_number_masked=mask, statement_period=f"{FY}-{m:02d}",
                transactions=txns, snapshot=snap,
            )
    return out


# ── harness ───────────────────────────────────────────────────────────────────

@pytest.fixture
def company(db, tmp_path, monkeypatch):
    """Isolated synthetic company; ``company.load(statements, months)`` imports PDFs."""
    monkeypatch.setenv("FI_DEFAULT_ENTITY_NAME", ENTITY)
    monkeypatch.setenv("FI_PARTNER_1_NAME", PARTNER_1)
    monkeypatch.setenv("FI_PARTNER_2_NAME", PARTNER_2)
    monkeypatch.delenv("FI_PRIVACY_ENTITY_NAME", raising=False)
    monkeypatch.delenv("FI_WASH_SALE_CSV", raising=False)
    monkeypatch.delenv("FI_CLASSIFIER_LOCALES", raising=False)
    # nothing from private/: owner accounts, intra-transfer words, wash-sale overlay
    monkeypatch.setattr(owner_draws, "OWNER_DRAW_LAST4", frozenset({"7771", "7772"}))
    monkeypatch.setattr(owner_draws, "PARTNER_BY_LAST4",
                        {"7771": "partner_1", "7772": "partner_2"})
    monkeypatch.setattr(local_backend, "_INTRA_XFER_RULES", [])
    monkeypatch.setattr(wash_sale, "_DEFAULT_CSV", tmp_path / "no_wash_sale.csv")
    monkeypatch.setattr(tax_estimator, "STATE_INCOME_RATE", D("0.05"))
    monkeypatch.setattr(memory, "_memory",
                        memory.ClassificationMemory(tmp_path / "memory.json"))
    monkeypatch.setattr(ai_backend, "_instance", local_backend.LocalBackend())

    parsed: dict[str, ParsedStatement] = {}

    class _Stub:
        def parse(self, path):
            return parsed[path.name]

    monkeypatch.setattr(BaseStatementParser, "extract_text", staticmethod(lambda p: ""))
    monkeypatch.setattr(ParserRegistry, "detect", classmethod(lambda cls, text: _Stub))

    def load(statements, months=range(1, 13)):
        folder = tmp_path / f"batch{len(list(tmp_path.glob('batch*')))}"
        folder.mkdir()
        for (key, m), stmt in statements.items():
            if m in months:
                name = f"{key}_{m:02d}.pdf"
                parsed[name] = stmt
                (folder / name).write_bytes(b"%PDF")
        report = api.import_statements(folder)
        assert report.failed == 0
        return report

    privacy._reset_session()
    yield types.SimpleNamespace(load=load)
    privacy._reset_session()


def _query(where: str, *args) -> list:
    with get_conn() as conn:
        return conn.execute(
            "SELECT t.*, a.institution FROM transactions t "
            "JOIN accounts a ON a.id = t.account_id WHERE " + where, args).fetchall()


def _codes(*descriptions: str) -> dict[str, set[str]]:
    return {d: {r["coa_code"] for r in _query("t.description = ?", d)} for d in descriptions}


def _check(name: str) -> dict:
    return next(c for c in api.audit_year(FY)["checks"] if c["name"] == name)


def _line(bs, code: str) -> D:
    return sum((x.amount for x in bs.lines if x.coa_code == code), D(0))


# ── 1. internal transfers ─────────────────────────────────────────────────────

def test_goal1_savings_and_brokerage_transfers_pair(company):
    company.load(_statements())
    rows = _query("t.description IN ('ONLINE TRANSFER TO SAVINGS', "
                  "'ONLINE TRANSFER FROM CHECKING', 'ACH TRANSFER TO BROKER_Y', "
                  "'EFT FUNDS RECEIVED')")
    assert len(rows) == 48  # 12 months x 2 pairs x 2 legs
    assert all(r["coa_code"] == "9000" and r["is_transfer"] and r["is_reconciled"]
               for r in rows)


def test_goal1_card_payment_legs_are_coded_as_transfers(company):
    company.load(_statements())
    rows = _query("t.description IN ('PAYMENT TO CREDIT CARD', 'PAYMENT THANK YOU', "
                  "'PAGO RECIBIDO GRACIAS')")
    assert len(rows) == 24
    assert all(r["coa_code"] == "9000" and r["is_transfer"] for r in rows)


def test_goal1_card_payment_pairs(company):
    company.load(_statements())
    report = api.reconcile_year(FY)
    assert (report.matched, report.unmatched) == (36, 0)
    assert _check("transfer_matching")["status"] == "pass"


# ── 2. partner accounts ───────────────────────────────────────────────────────

def test_goal2_partner_money_in_and_out(company):
    company.load(_statements())
    assert _codes("TRANSFER FROM ACCT x7771", "DEPOSITO DE SOCIO x7772",
                  "TRANSFER TO ACCT x7771", "TRANSFERENCIA A CUENTA x7772") == {
        "TRANSFER FROM ACCT x7771": {"3010"}, "DEPOSITO DE SOCIO x7772": {"3010"},
        "TRANSFER TO ACCT x7771": {"3040"}, "TRANSFERENCIA A CUENTA x7772": {"3040"}}
    assert not _query("t.coa_code IN ('3010','3040') AND t.is_transfer = 1")


# ── 3. coding and P&L ─────────────────────────────────────────────────────────

def test_goal3_coding_and_form_1065(company):
    company.load(_statements())
    expected = {
        "5021": ("ADP PAYROLL SALARY", "NOMINA EMPLEADOS"),
        "5040": ("IRS USATAXPYMT PAYROLL 941", "IRS EFTPS NOMINA"),
        "5010": ("QUICKBOOKS SUBSCRIPTION", "SUSCRIPCION SOFTWARE",
                 "ADOBE CREATIVE CLOUD", "SUSCRIPCION ADOBE"),
        "5020": ("MONTHLY SERVICE FEE", "COMISION BANCARIA"),
        "5045": ("MO DOR PTET PAYMENT", "PAGO IMPUESTO PTE HACIENDA ESTATAL"),
        "3040": ("IRS USATAXPYMT 1040ES ESTIMATED",),
        "4010": ("REALIZED GAIN TICKER_SEC1",),
        "5070": ("REALIZED LOSS TICKER_SEC2",),
        "4020": ("CUSTOMER DEPOSIT", "CUSTOMER DEPOSIT PAGO DE CLIENTE"),
    }
    for code, descriptions in expected.items():
        assert _codes(*descriptions) == {d: {code} for d in descriptions}
    assert not _query("t.coa_code IN ('', '9999', '5999')")

    f = api.generate_form_1065(FY)
    assert f.total_income == D(121380)
    assert f.total_deductions == D(49580)
    assert f.ordinary_business_income == D(71800)
    assert (f.net_short_term_capital_gain, f.net_long_term_capital_gain) == (D(200), D(0))
    assert f.deduction_lines["9_salaries_wages"] == D(36000)
    assert f.deduction_lines["14_taxes_licenses"] == D(10400)  # 9600 payroll + 800 PTET
    assert f.deduction_lines["20_other_deductions"] == D(3180)  # 3000 + 180


# ── 4. balance sheet ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("period, assets, owed, equity, net", [
    (f"{FY}-06", 44210, 300, 43910, 35310),
    (f"{FY}-12", 81450, 600, 80850, 72000),
], ids=["mid_year", "year_end"])
def test_goal4_balance_sheet_balances(company, period, assets, owed, equity, net):
    company.load(_statements())
    bs = api.generate_balance_sheet(FY, period)
    assert (bs.total_assets, bs.total_liabilities) == (D(assets), D(owed))
    assert (bs.total_equity, bs.net_income) == (D(equity), D(net))
    assert bs.is_balanced
    assert _line(bs, "3040") == D(-1400)


def test_goal4_year_end_equity_lines_and_rollforward(company):
    company.load(_statements())
    bs = api.generate_balance_sheet(FY, f"{FY}-12")
    # the sheet's retained earnings is a residual, so pin it to the opening equity
    assert (_line(bs, "3010"), _line(bs, "3020")) == (D(5250), D(5000))
    assert _check("equity_rollforward")["status"] in ("pass", "not_applicable")


def test_goal4_mid_year_equity_lines(company):
    company.load(_statements())
    bs = api.generate_balance_sheet(FY, f"{FY}-06")
    assert (_line(bs, "3010"), _line(bs, "3020")) == (D(5000), D(5000))


# ── 5. tax basis ──────────────────────────────────────────────────────────────

def test_goal5_quarter_to_date_then_full_year(company):
    statements = _statements()
    company.load(statements, months=range(1, 8))  # Jan-Jul
    q = api.pte_estimate(FY)
    assert (q.basis, q.through_period, q.months_covered) == ("quarter_to_date", f"{FY}-06", 6)
    assert q.ytd_net_income == D(35310)
    assert q.total_annual_tax == D("3531.00")
    assert q.required_to_date == D("1765.50")
    assert (q.paid_ytd, q.remaining_balance) == (D(800), D("2731.00"))
    with pytest.raises(api.IncompleteYearError):
        api.generate_form_1065(FY)

    company.load(statements, months=range(8, 13))
    y = api.pte_estimate(FY)
    assert (y.basis, y.months_covered) == ("full_year", 12)
    assert (y.ytd_net_income, y.total_annual_tax) == (D(72000), D("3600.00"))
    assert (y.paid_ytd, y.remaining_balance) == (D(800), D("2800.00"))
    assert not api.generate_form_1065(FY).provisional


def test_goal5_one_missing_month_in_one_account_is_not_full_year(company):
    statements = _statements()
    del statements[("sav", 8)]
    company.load(statements)
    q = api.pte_estimate(FY)
    assert (q.basis, q.through_period) == ("quarter_to_date", f"{FY}-06")
    assert q.total_annual_tax == D("3531.00")


def test_goal5_full_year_requires_tie_out(company):
    statements = _statements()
    statements[("chk", 12)].snapshot.ending_balance += D(100)
    company.load(statements)
    assert _check("statement_tieout")["status"] == "fail"  # the audit does see it
    assert api.pte_estimate(FY).basis != "full_year"


# ── 6. continuity ─────────────────────────────────────────────────────────────

def test_goal6_clean_year_passes_balance_checks(company):
    company.load(_statements())
    assert _check("account_continuity")["status"] == "pass"
    assert _check("statement_tieout")["status"] == "pass"


def test_goal6_broken_month_to_month_balance_fails_audit(company):
    statements = _statements()
    for m in range(3, 13):  # every statement still ties; only Feb -> Mar breaks
        statements[("sav", m)].snapshot.beginning_balance += D(100)
        statements[("sav", m)].snapshot.ending_balance += D(100)
    company.load(statements)
    assert _check("statement_tieout")["status"] == "pass"
    continuity = _check("account_continuity")
    assert continuity["status"] == "fail"
    assert [(d["period"], d["opening_minus_prior_closing"]) for d in continuity["details"]] \
        == [(f"{FY}-03", "100.00")]
    assert api.audit_year(FY)["status"] == "fail"


# ── 7. nothing identifying reaches a remote AI ────────────────────────────────

def test_goal7_remote_ai_payload_has_no_identifiers(company, monkeypatch):
    sent: list = []

    class _FakeAnthropic:
        def __init__(self, **_kw):
            self.messages = types.SimpleNamespace(create=self._create)

        @staticmethod
        def _create(**kwargs):
            sent.append(kwargs)
            answer = json.dumps({"coa_code": "5080", "coa_name": "Other Operating Expenses",
                                 "is_transfer": False, "confidence": 0.9})
            return types.SimpleNamespace(
                stop_reason="end_turn",
                content=[types.SimpleNamespace(type="text", text=answer)])

    module = types.ModuleType("anthropic")
    module.Anthropic = _FakeAnthropic
    monkeypatch.setitem(sys.modules, "anthropic", module)
    monkeypatch.setenv("FI_ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.delenv("FI_AI_ESCALATE_UNMATCHED", raising=False)
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "redact")
    monkeypatch.setattr(cfg, "PRIVACY_ENTITY_NAME", "")
    monkeypatch.setattr(ai_backend, "_instance", ai_backend.build_backend("anthropic"))

    number = "4400123456789"  # redaction: allow (synthetic)
    # unknown vendors: no local rule matches, so each row is sent to the remote model
    leaky = [
        _t(1, 20, f"Zyxco servicios ACCT {number}", -11),
        _t(1, 21, "Qorvex charge acct ending 9164", -12),
        # an inflow, so the seeded "INCFILE LLC" expense memory cannot claim it locally
        _t(1, 22, f"vantrel widgets / {ENTITY}", 13),
        _t(1, 23, f"Reembolso blorpa {PARTNER_1}", -14),
        _t(1, 24, f"Pago a {PARTNER_2} mensualidad drennik", -16),
    ]
    company.load(_statements({("chk", 1): leaky}), months=[1])

    payload = json.dumps(sent, ensure_ascii=False, default=str).casefold()
    markers = ("zyxco", "qorvex", "vantrel", "blorpa", "drennik")
    assert all(mark in payload for mark in markers)  # the rows were really sent
    needles = (number, number[-4:], "9164", "entity_a", "testpartner", "testholder")
    # count only: never echo the payload
    assert sum(n.casefold() in payload for n in needles) == 0


def test_goal5_annual_form_is_refused_until_statements_match(company):
    statements = _statements()
    statements[("sav", 8)].snapshot.ending_balance += D(100)  # Aug ties no more, Sep opens low
    company.load(statements)
    q = api.pte_estimate(FY)
    assert (q.basis, q.through_period) == ("quarter_to_date", f"{FY}-06")
    with pytest.raises(api.IncompleteYearError):
        api.generate_form_1065(FY)
    assert api.generate_form_1065(FY, allow_partial=True).provisional
    assert "2 statement(s) do not match" in _check("period_coverage")["summary"]


def test_a_shared_company_suffix_is_not_a_memory_match(tmp_path):
    mem = memory.ClassificationMemory(tmp_path / "m.json")
    assert mem.lookup("VANTREL WIDGETS / ENTITY_A HOLDINGS LLC", -10) is None
    assert mem.lookup("INCFILE.COM LLC", -10)[0] == "5071"


@pytest.mark.parametrize("opening, refused", [(0, False), (40, True), (None, True)])
def test_goal4_balance_sheet_before_an_account_was_opened(company, opening, refused):
    statements = {k: v for k, v in _statements().items() if not (k[0] == "brk" and k[1] < 8)}
    statements[("brk", 8)].snapshot.beginning_balance = None if opening is None else D(opening)
    company.load(statements)
    if refused:  # it held money before its first statement, or nobody can tell
        with pytest.raises(AggregationGap):
            api.generate_balance_sheet(FY, f"{FY}-03")
        return
    bs = api.generate_balance_sheet(FY, f"{FY}-03")
    assert bs.is_balanced
    assert [s["reason"] for s in bs.coverage["skipped_snapshots"]] \
        == [f"account opened after {FY}-03"]


@pytest.mark.parametrize("owed_before", [0, 75])
def test_goal4_card_opened_later_is_judged_by_its_first_statement(company, owed_before):
    statements = {k: v for k, v in _statements().items() if not (k[0] == "card" and k[1] < 8)}
    snap = statements[("card", 8)].snapshot
    snap.beginning_balance = None  # card parsers do not read it
    snap.ending_balance = D(50 + owed_before)  # August: 200 charged, 150 paid
    company.load(statements)
    if owed_before:
        with pytest.raises(AggregationGap):
            api.generate_balance_sheet(FY, f"{FY}-03")
    else:
        assert api.generate_balance_sheet(FY, f"{FY}-03").is_balanced
