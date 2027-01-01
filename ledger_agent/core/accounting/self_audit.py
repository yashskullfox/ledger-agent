"""
accounting/self_audit.py  –  CPA-style self-audit of a fiscal year's figures
============================================================================

Every check returns a ``CheckResult`` with status ``pass`` / ``warn`` / ``fail`` /
``not_applicable`` and machine-readable ``details``.  Details reference accounts by
their opaque internal id and type only — never by account number or institution
name — so the report can be passed through the MCP / bridge privacy layer safely.

Checks
------
statement_tieout       opening + Σ transactions == closing, per bank statement
account_continuity     opening(N) == closing(N-1), per account, consecutive months
period_coverage        every active account has a statement for every month
unclassified           transactions with no / suspense COA code (9999, 5999)
unknown_coa_codes      transactions coded with a code missing from the chart of accounts
transfer_matching      internal transfers pair up across the entity's own accounts
owner_draw_candidates  outgoing transfers to unlisted outside accounts (possible owner draws)
tax_payment_ambiguous  federal tax payments with no payroll (941/940) vs 1040-ES cue (C-05)
trade_term_unknown     realised trades whose holding term the statement did not state
k1_allocation          partner P/L % sum to 100 % and K-1 lines sum to Form 1065
income_consistency     balance-sheet net income vs Form 1065 book income
equity_rollforward     opening equity + NI + contributions - distributions vs closing equity

Pure module: SQLite via ``get_conn`` + other core accounting modules only.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal

from ledger_agent.core.accounting.continuity import (
    _dec,
    _snapshots,
    find_continuity,
)

TOLERANCE = Decimal("0.01")
# Account types whose statement ending balance is fully explained by its transactions.
# Brokerage balances also move with market prices; credit-card parsers do not capture an
# opening balance — both are reported as not_applicable for the tie-out.
TIEOUT_TYPES = {"checking", "savings"}
SUSPENSE_CODES = {"9999", "5999"}
TERM_UNKNOWN_TAG = "term_unknown"  # set by the brokerage parsers (C-02)


@dataclass
class CheckResult:
    name: str
    status: str  # pass | warn | fail | not_applicable
    summary: str
    details: list[dict] = field(default_factory=list)


@dataclass
class AuditReport:
    fiscal_year: int
    status: str = "pass"  # worst status across checks
    checks: list[CheckResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "fiscal_year": self.fiscal_year,
            "status": self.status,
            "checks": [asdict(c) for c in self.checks],
        }


_RANK = {"not_applicable": 0, "pass": 0, "warn": 1, "fail": 2}


def check_statement_tieout(conn, entity_id: str, fiscal_year: int) -> CheckResult:
    breaks, checked, skipped = [], 0, 0
    for aid, typ, per, beg, end, _start in _snapshots(conn, entity_id, fiscal_year):
        b, e = _dec(beg), _dec(end)
        if typ not in TIEOUT_TYPES or b is None or e is None:
            skipped += 1
            continue
        rows = conn.execute(
            "SELECT amount FROM transactions WHERE account_id=? AND statement_period=?",
            (aid, per),
        ).fetchall()
        total = sum((Decimal(str(r[0])) for r in rows), Decimal("0"))
        checked += 1
        diff = (b + total - e).quantize(Decimal("0.01"))
        if abs(diff) > TOLERANCE:
            breaks.append({
                "account_id": aid, "account_type": typ, "period": per,
                "unexplained": str(diff), "transaction_count": len(rows),
            })
    if not checked:
        return CheckResult("statement_tieout", "not_applicable",
                           f"No bank statements with opening balances ({skipped} skipped).")
    status = "fail" if breaks else "pass"
    return CheckResult(
        "statement_tieout", status,
        f"{checked - len(breaks)}/{checked} bank statements tie out "
        f"(opening + transactions = closing); {skipped} not checkable "
        "(brokerage / no opening balance).",
        breaks,
    )


def check_account_continuity(conn, entity_id: str, fiscal_year: int) -> CheckResult:
    res = find_continuity(conn, entity_id, fiscal_year)
    breaks, gaps, checked = res.breaks, res.gaps, res.checked
    if breaks:
        status = "fail"
    elif gaps:
        status = "warn"
    elif checked:
        status = "pass"
    else:
        status = "not_applicable"
    return CheckResult(
        "account_continuity", status,
        f"{checked - len(breaks)}/{checked} month-to-month openings match the prior closing; "
        f"{len(gaps)} gap(s) where a month is missing between statements.",
        breaks + [dict(g, kind="missing_month") for g in gaps],
    )


def check_period_coverage(entity_id: str, fiscal_year: int) -> CheckResult:
    from ledger_agent.core.accounting.period_coverage import compute_period_coverage

    cov = compute_period_coverage(entity_id, fiscal_year)
    missing = [{"account_id": a, "missing_months": m} for a, m in cov.missing.items() if m]
    unreconciled = sum(len(m) for m in cov.unreconciled.values())
    status = "pass" if cov.is_full_year else "warn"
    return CheckResult(
        "period_coverage", status,
        f"Basis {cov.basis}: months 1–{cov.complete_through_month} complete for every account"
        + (f"; {sum(len(d['missing_months']) for d in missing)} statement(s) missing" if missing else "")
        + (f"; {unreconciled} statement(s) do not match the books" if unreconciled else "") + ".",
        missing + [{"account_id": a, "unreconciled_months": m}
                   for a, m in cov.unreconciled.items()],
    )


def check_unclassified(txns) -> CheckResult:
    items = [t for t in txns if not t.is_transfer and (not t.coa_code or t.coa_code in SUSPENSE_CODES)]
    total = sum((abs(Decimal(str(t.amount))) for t in items), Decimal("0"))
    by_code: dict[str, int] = {}
    for t in items:
        by_code[t.coa_code or "none"] = by_code.get(t.coa_code or "none", 0) + 1
    return CheckResult(
        "unclassified", "warn" if items else "pass",
        f"{len(items)} transaction(s) unclassified or in suspense (absolute total {total:.2f}).",
        [{"coa_code": k, "count": v} for k, v in sorted(by_code.items())],
    )


def check_unknown_codes(conn, txns) -> CheckResult:
    known = {r[0] for r in conn.execute("SELECT code FROM coa").fetchall()}
    unknown: dict[str, int] = {}
    for t in txns:
        if t.coa_code and t.coa_code not in known and t.coa_code not in SUSPENSE_CODES:
            unknown[t.coa_code] = unknown.get(t.coa_code, 0) + 1
    return CheckResult(
        "unknown_coa_codes", "fail" if unknown else "pass",
        f"{sum(unknown.values())} transaction(s) use codes missing from the chart of accounts.",
        [{"coa_code": k, "count": v} for k, v in sorted(unknown.items())],
    )


def same_account_reversals(legs) -> list[tuple]:
    """C-27/C-28: (out, in) pairs within one account among ``legs`` (unpaired transfer legs).

    Both flagged ``is_transfer``, opposite amounts, at most ``MATCH_WINDOW_DAYS`` apart.
    First each-other's-only-candidate pairs (``resolved_by`` "unique"), then the rest
    greedily by smallest date gap, earliest date, lowest id ("nearest_date").  Read-only.
    """
    from ledger_agent.core.intelligence.reconciler import MATCH_WINDOW_DAYS

    class Reversal(tuple):
        resolved_by = "unique"

    legs = [t for t in legs if t.is_transfer and t.account_id and t.amount]
    candidates = [
        [j for j, b in enumerate(legs)
         if b.account_id == a.account_id and b.amount == -a.amount
         and abs((b.date - a.date).days) <= MATCH_WINDOW_DAYS]
        for a in legs
    ]
    pairs = [
        Reversal((a, legs[c[0]])) for i, (a, c) in enumerate(zip(legs, candidates))
        if a.amount < 0 and len(c) == 1 and candidates[c[0]] == [i]
    ]
    used = {t.id for pair in pairs for t in pair}
    remaining = sorted(
        ((a, legs[j]) for a, c in zip(legs, candidates) if a.amount < 0 for j in c),
        key=lambda p: (abs((p[1].date - p[0].date).days), min(p[0].date, p[1].date),
                       sorted((p[0].id, p[1].id))),
    )
    for out, inc in remaining:
        if out.id not in used and inc.id not in used:
            pair = Reversal((out, inc))
            pair.resolved_by = "nearest_date"
            pairs.append(pair)
            used.update((out.id, inc.id))
    return pairs


def check_transfer_matching(txns) -> CheckResult:
    """Pair internal-transfer legs with ``reconciler.reconcile``.

    ``reconcile`` returns ``(matches, unmatched)`` where each match is a
    ``ReconciliationMatch(outgoing, incoming, delta_days)`` NamedTuple.  Since R-03
    it is pure (no mutation, already-``is_reconciled`` legs are still paired) and
    never pairs two legs in the same account — such legs come back unmatched.  The
    same-account guard below is kept as a defensive check.  C-27: unmatched legs that
    reverse each other within one account are reported apart and do not warn.
    """
    from ledger_agent.core.intelligence.reconciler import reconcile
    from ledger_agent.core.models import TransactionType

    transfers = [t for t in txns if t.is_transfer]
    if not transfers:
        return CheckResult("transfer_matching", "not_applicable", "No internal transfers.")
    matched, unmatched = reconcile(transfers)
    # Legs flagged is_transfer but typed debit/credit are outside reconcile()'s scope.
    untyped = sum(
        1 for t in transfers
        if t.transaction_type not in (TransactionType.TRANSFER_IN, TransactionType.TRANSFER_OUT)
    )
    reversals = same_account_reversals(unmatched)
    reversed_ids = {t.id for pair in reversals for t in pair}
    unmatched = [t for t in unmatched if t.id not in reversed_ids]
    same_acct = [
        m for m in matched
        if m.outgoing.account_id and m.outgoing.account_id == m.incoming.account_id
    ]
    details = [
        {"kind": "unmatched", "account_id": t.account_id, "period": t.statement_period,
         "date": str(t.date), "amount": str(t.amount)}
        for t in unmatched
    ] + [
        {"kind": "same_account_pair", "account_id": m.outgoing.account_id,
         "period": m.outgoing.statement_period, "out_date": str(m.outgoing.date),
         "in_date": str(m.incoming.date), "amount": str(abs(m.outgoing.amount))}
        for m in same_acct
    ] + [
        {"kind": "same_account_reversal", "account_id": out.account_id,
         "period": out.statement_period, "out_date": str(out.date),
         "in_date": str(inc.date), "amount": str(abs(out.amount)),
         "resolved_by": pair.resolved_by}
        for pair in reversals
        for out, inc in [pair]
    ]
    status = "warn" if unmatched or same_acct else "pass"
    return CheckResult(
        "transfer_matching", status,
        f"{len(matched) - len(same_acct)} transfer pair(s) matched across accounts, "
        f"{len(unmatched)} unmatched leg(s) "
        "(unmatched legs may be third-party payments mis-flagged as internal transfers, "
        "or the other account's statement is missing)."
        + (f" {len(same_acct)} pair(s) matched within the same account." if same_acct else "")
        + (f" {len(reversals)} same-account reversal pair(s), netting to zero."
           if reversals else "")
        + (f" {untyped} transfer-flagged leg(s) not typed transfer_in/out were not paired."
           if untyped else ""),
        details,
    )


def check_owner_draw_candidates(txns) -> CheckResult:
    """C-04 / D2: transfers out to an account outside the entity that is not on the
    private owner-draw list. The owner decides whether each is a draw (3040)."""
    from ledger_agent.core.intelligence.owner_draws import (
        OWNER_DRAW_CANDIDATE_TAG,
        account_refs,
        known_account_last4,
    )

    items = []
    own_cache: dict[str, frozenset[str]] = {}
    for t in txns:
        if OWNER_DRAW_CANDIDATE_TAG not in (t.tags or []):
            continue
        # Re-check against the entity's accounts as stored now: an account imported
        # after the transfer was parsed is an internal destination, not a candidate.
        refs = account_refs(f"{t.description} {t.raw_description}")
        if t.account_id not in own_cache:
            own_cache[t.account_id] = known_account_last4(t.account_id or None)
        if refs and all(r in own_cache[t.account_id] for r in refs):
            continue
        items.append(t)
    details = [
        {"account_id": t.account_id, "period": t.statement_period, "date": str(t.date),
         "amount": str(t.amount), "coa_code": t.coa_code}
        for t in items
    ]
    return CheckResult(
        "owner_draw_candidates", "warn" if items else "pass",
        f"{len(items)} transfer(s) out to an unlisted outside account — confirm whether "
        "each is an owner draw (add its last 4 digits to OWNER_DRAW_ACCOUNTS in the "
        "private config) or a payment.",
        details,
    )


def check_tax_payment_ambiguous(txns) -> CheckResult:
    """C-05 / D3: federal tax payments whose memo does not say payroll deposit (5040,
    deductible) or partner 1040-ES (3040, draw); they sit in suspense 9999."""
    from ledger_agent.core.accounting.withholding import AMBIGUOUS_TAX_TAG

    items = [t for t in txns if AMBIGUOUS_TAX_TAG in (t.tags or [])]
    total = sum((abs(Decimal(str(t.amount))) for t in items), Decimal("0"))
    return CheckResult(
        "tax_payment_ambiguous", "warn" if items else "pass",
        f"{len(items)} federal tax payment(s) could not be told apart as payroll-tax "
        f"deposit vs partner 1040-ES (absolute total {total:.2f}); coded 9999 until reviewed.",
        [{"account_id": t.account_id, "period": t.statement_period, "date": str(t.date),
          "amount": str(t.amount), "coa_code": t.coa_code} for t in items],
    )


def check_trade_term_unknown(txns) -> CheckResult:
    """C-02: realised trades booked short-term only because the statement gave no
    holding term — a long-term lot among them would be misreported on Schedule K."""
    items = [t for t in txns if TERM_UNKNOWN_TAG in (t.tags or [])]
    by_code: dict[str, int] = {}
    for t in items:
        by_code[t.coa_code or "none"] = by_code.get(t.coa_code or "none", 0) + 1
    return CheckResult(
        "trade_term_unknown", "warn" if items else "pass",
        f"{len(items)} realised trade(s) with no holding term on the statement, booked "
        "short-term — confirm against the 1099-B.",
        [{"coa_code": k, "count": v} for k, v in sorted(by_code.items())],
    )


def k1_inputs(core, fiscal_year: int) -> tuple[dict, list]:
    """Partners and their K-1s for :func:`check_k1_allocation`.

    ``core`` is the ``ledger_agent.core.api`` module, passed in by the caller so this
    module never imports it (no api <-> self_audit import cycle).
    """
    partners = core._build_partners()
    return partners, [core.generate_k1(fiscal_year, pid, allow_partial=True) for pid in partners]


def check_k1_allocation(f1065, partners: dict, k1s: list) -> CheckResult:
    pl_sum = sum((p[2] for p in partners.values()), Decimal("0"))
    cap_sum = sum((p[1] for p in partners.values()), Decimal("0"))
    details = []
    status = "pass"
    if abs(pl_sum - 1) > Decimal("0.0001") or abs(cap_sum - 1) > Decimal("0.0001"):
        status = "fail"
        details.append({"issue": "percentages_do_not_sum_to_100",
                        "profit_loss_pct_sum": str(pl_sum), "capital_pct_sum": str(cap_sum)})
    for line, total in (
        ("ordinary_income_loss", f1065.ordinary_business_income),
        ("net_stcg", f1065.net_short_term_capital_gain),
        ("net_ltcg", f1065.net_long_term_capital_gain),
        ("dividend_income", f1065.dividend_income),
        ("interest_income", f1065.interest_income),
    ):
        k_sum = sum((getattr(k, line) for k in k1s), Decimal("0"))
        diff = (k_sum - total).quantize(Decimal("0.01"))
        # R-05: the remainder cent goes to the last partner, so this must tie exactly.
        if diff:
            status = "fail"
            details.append({"line": line, "k1_sum_minus_1065": str(diff)})
    return CheckResult(
        "k1_allocation", status,
        f"{len(k1s)} partner K-1(s); allocation "
        + ("ties to Form 1065." if status == "pass" else "does NOT tie to Form 1065."),
        details,
    )


def check_income_consistency(
    bs, f1065, *, wash_sale_disallowed: Decimal = Decimal("0"),
    equity_draws: Decimal | None = None,
) -> CheckResult:
    """Balance-sheet NI vs 1065 book income, like with like (R-06).

    By design the two differ only by (a) wash-sale disallowance, which is tax-only and
    already inside the 1065 Schedule K lines, and (b) 5050 equity draws, an expense line
    on the balance sheet that the 1065 excludes.  Both are normalised away here.
    """
    if equity_draws is None:
        pnl = getattr(bs, "pnl", None)
        equity_draws = pnl.equity_draws if pnl is not None else Decimal("0")
    book_1065 = (
        f1065.ordinary_business_income + f1065.net_short_term_capital_gain
        + f1065.net_long_term_capital_gain + f1065.dividend_income
        + f1065.interest_income - f1065.investment_interest_expense
        - wash_sale_disallowed          # tax-only: not book income
    )
    diff = (bs.net_income + equity_draws - book_1065).quantize(Decimal("0.01"))
    status = "pass" if abs(diff) <= Decimal("1.00") else "warn"
    return CheckResult(
        "income_consistency", status,
        "Balance-sheet net income "
        + ("agrees with" if status == "pass" else "differs from")
        + " Form 1065 book income (ordinary + Schedule K portfolio items; "
        "wash-sale disallowance and 5050 equity draws normalised).",
        [] if status == "pass" else [{"balance_sheet_minus_1065": str(diff),
                                      "note": "unexplained after normalising wash-sale and "
                                              "equity-draw codes; review."}],
    )


def check_equity_rollforward(components: tuple, uncounted: list = ()) -> CheckResult:
    """R-04: prior year-end equity + NI + contributions (3010) - distributions (3040)
    must equal year-end equity (A - L).  Reports the UNEXPLAINED amount.

    NI is the balance sheet's own (R-06 will unify it with the 1065 book income).
    R-11: unrealised market movement on brokerage holdings is its own component
    (``unrealised_method`` says ``cost_basis`` or ``approximate``), so "unexplained" holds
    only real gaps.

    ``components`` is ``api._equity_rollforward_components(fiscal_year, bs)``'s result
    ``(comp, reason)``; the caller computes it, so this module never imports api.
    R-20: ``uncounted`` is ``api._equity_uncounted_by_class``'s result; it is reported
    only when the check warns.
    """
    comp, reason = components
    if comp is None:
        return CheckResult("equity_rollforward", "not_applicable", reason)
    un = comp["unexplained"]
    ok = abs(un) <= Decimal("1.00")
    summary = (
        "Opening equity + net income + contributions - distributions "
        f"+ unrealised market movement ({comp['unrealised_method']}) "
        + ("agrees with" if ok else "does NOT agree with")
        + f" closing equity (unexplained {un})."
    )
    details = [{k: str(v) for k, v in comp.items()}]
    if not ok:
        total = sum((amount for _, _, amount in uncounted), Decimal("0"))
        details[0]["explained_by_uncounted"] = abs(un - total) <= Decimal("1.00")
        details += [{"kind": "uncounted", "class": c, "rows": n, "amount": str(amount)}
                    for c, n, amount in uncounted]
        summary += _uncounted_suffix({c: n for c, n, _ in uncounted})
    return CheckResult("equity_rollforward", "pass" if ok else "warn", summary, details)


def _uncounted_suffix(rows: dict) -> str:
    groups = (
        ("unpaired transfer legs", ("transfer_unpaired",)),
        ("same-account reversal legs (net to zero)", ("transfer_reversal",)),
        ("owner-draw candidate rows", ("owner_draw_candidate",)),
        ("balance-sheet-coded rows", ("1xxx", "2xxx")),
        ("suspense rows", ("9999",)),
        ("other rows", ("other",)),
    )
    counts = [(sum(rows.get(c, 0) for c in classes), label) for label, classes in groups]
    parts = ", ".join(f"{n} {label}" for n, label in counts if n)
    if not parts:
        return ""
    return (f" Rows not counted, of which: {parts}; review them as partner "
            "contributions/distributions or transfers to accounts not imported.")


def run_self_audit(fiscal_year: int, core) -> AuditReport:
    """``core`` is the ``ledger_agent.core.api`` module (``api.audit_year`` passes it in),
    so this module never imports api and there is no import cycle."""
    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder
    from ledger_agent.core.database import get_conn, init_db

    init_db()
    entity, periods = core._entity_and_periods(fiscal_year)
    report = AuditReport(fiscal_year=fiscal_year)
    if not periods:
        report.status = "fail"
        report.checks.append(CheckResult("data_present", "fail", "No statement data for this year."))
        return report

    txns = core._transactions_for_year(fiscal_year)
    f1065 = core.generate_form_1065(fiscal_year, allow_partial=True)
    last = core._best_snapshot_period(fiscal_year) or periods[-1]
    bs = BalanceSheetBuilder(entity.id, last, pl_periods=periods).build()

    with get_conn() as conn:
        report.checks.append(check_statement_tieout(conn, entity.id, fiscal_year))
        report.checks.append(check_account_continuity(conn, entity.id, fiscal_year))
        report.checks.append(check_unknown_codes(conn, txns))
    report.checks.append(check_period_coverage(entity.id, fiscal_year))
    report.checks.append(check_unclassified(txns))
    report.checks.append(check_transfer_matching(txns))
    report.checks.append(check_owner_draw_candidates(txns))
    report.checks.append(check_tax_payment_ambiguous(txns))
    report.checks.append(check_trade_term_unknown(txns))
    report.checks.append(check_k1_allocation(f1065, *k1_inputs(core, fiscal_year)))
    from ledger_agent.core.accounting.wash_sale import disallowed_by_term
    _ws = sum(disallowed_by_term(entity_id=entity.id, fiscal_year=fiscal_year), Decimal("0"))
    report.checks.append(check_income_consistency(bs, f1065, wash_sale_disallowed=_ws))
    eq_components = core._equity_rollforward_components(fiscal_year, bs)
    uncounted = core._equity_uncounted_by_class(fiscal_year)
    report.checks.append(check_equity_rollforward(eq_components, uncounted))

    worst = max((_RANK[c.status] for c in report.checks), default=0)
    report.status = {0: "pass", 1: "warn", 2: "fail"}[worst]

    try:
        from ledger_agent.core.audit import audit

        audit(
            "report.self_audit",
            entity_id=entity.id,
            fiscal_year=fiscal_year,
            status=report.status,
            checks={c.name: c.status for c in report.checks},
        )
    except Exception:  # audit trail must never break reporting
        pass
    return report
