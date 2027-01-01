"""R-18 equity roll-forward diagnostic, structure only (OWNER-RUN via goal_check --diag equity Y).

Every output line is built from fixed words, signs, True/False and counts; no amount, date,
name or account id is printed.  All reads go to a temporary copy of the database (the source
is opened read-only), so the source is never migrated or written.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import tempfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

ZERO = Decimal("0")
COMPONENTS = ("opening_equity", "net_income", "contributions", "distributions",
              "unrealised_market_movement", "expected_closing", "closing_equity")
METHODS = ("cost_basis", "approximate", "none")
BUCKETS = ("revenue", "opex", "payroll", "taxes", "trades", "transfers", "equity", "other")
_CODE_BUCKETS = {"9000": "transfers", "4010": "trades", "4011": "trades", "5070": "trades",
                 "5075": "trades", "5021": "payroll", "5040": "payroll", "5050": "taxes",
                 "5055": "taxes"}
CLASSES = ("transfer_paired", "transfer_unpaired", "owner_draw_candidate",
           "1xxx", "2xxx", "9999", "other")
HINTS = ("own_last4_in_db", "last4_not_in_db", "partner_word", "none")
_TRANSFER_WORD_RE = re.compile(r"zelle|transfer|xfer|\bwire\b", re.IGNORECASE)


def _sign(x: Decimal) -> str:
    return "plus" if x > 0 else "minus" if x < 0 else "none"


def _explains(value: Decimal, unexplained: Decimal) -> bool:
    """Same size (sign ignored) within 1 percent or $1; False when nothing is unexplained."""
    un = abs(unexplained)
    if un <= 1:
        return False
    return abs(abs(value) - un) <= max(Decimal("1"), un / 100)


def _bucket(value: Decimal, base: Decimal) -> str:
    """|value| as a percentage of |base|, as a word (zero base counts as ge25)."""
    if not base:
        return "ge25"
    pct = abs(value) * 100 / abs(base)
    return next((f"lt{n}" for n in (1, 5, 10, 25) if pct < n), "ge25")


def _row_bucket(code: str, is_transfer: bool) -> str:
    if is_transfer:
        return "transfers"
    if code in _CODE_BUCKETS:
        return _CODE_BUCKETS[code]
    return {"3": "equity", "4": "revenue", "5": "opex"}.get(code[:1], "other")


def _close(value: Decimal, target: Decimal) -> bool:
    """Signed equality within 1 percent of the target or $1."""
    return abs(value - target) <= max(Decimal("1"), abs(target) / 100)


def _decomposition_lines(head: str, facts: dict, un: Decimal) -> list[str]:
    rows = [(i, a) for i, a in enumerate(facts["accounts"], 1) if "residual" in a]
    out = []
    for i, a in rows:
        residual = a["residual"].quantize(Decimal("0.01"))
        out.append(f"{head} account={i} type={a['type']} residual_sign={_sign(residual)} "
                   f"residual_share={_bucket(residual, un) if residual else 'lt1'}")
    for i, a in rows:
        out += [f"{head} account={i} bucket={name} sign={_sign(a['buckets'][name])} "
                f"share={_bucket(a['buckets'][name], a['delta'])}"
                for name in BUCKETS if name in a["buckets"]]
    total = sum((a["residual"] for _, a in rows), ZERO)
    uncounted = facts["uncounted_rows"]
    return out + [
        f"{head} sum_residuals_eq_unexplained={_close(total, un)}",
        f"{head} uncounted_rows_eq_unexplained={_explains(uncounted, un)}",
        f"{head} residuals_plus_uncounted_eq_unexplained={_close(total + uncounted, un)}",
    ]


def _uncounted_class(txn, paired_ids: set) -> str:
    from ledger_agent.core.intelligence.owner_draws import OWNER_DRAW_CANDIDATE_TAG

    if txn.is_transfer:
        return "transfer_paired" if txn.id in paired_ids else "transfer_unpaired"
    if OWNER_DRAW_CANDIDATE_TAG in (txn.tags or []):
        return "owner_draw_candidate"
    code = txn.coa_code or ""
    if code == "9999":
        return code
    return {"1": "1xxx", "2": "2xxx"}.get(code[:1], "other")


def _counterparty_hint(description: str, db_last4: set[str]) -> str:
    """Which cue a description carries; the digits and text are never returned."""
    from ledger_agent.core.intelligence.owner_draws import account_refs

    refs = set(account_refs(description or ""))
    if refs:
        return "own_last4_in_db" if refs & db_last4 else "last4_not_in_db"
    return "partner_word" if _TRANSFER_WORD_RE.search(description or "") else "none"


def _classify_uncounted(txns, uncounted, db_last4: set[str]) -> list[tuple]:
    """(class, amount, direction, hint) per uncounted row."""
    from ledger_agent.core.intelligence.reconciler import matched_leg_ids, reconcile
    from ledger_agent.core.models import TransactionType

    # reconcile pairs by type; type each transfer leg by its sign (copies only).
    legs = [replace(t, transaction_type=TransactionType.TRANSFER_OUT if t.amount < 0
                    else TransactionType.TRANSFER_IN) for t in txns if t.is_transfer]
    paired = set(matched_leg_ids(reconcile(legs)[0]))
    return [(_uncounted_class(t, paired), Decimal(str(t.amount)),
             "out" if t.amount < 0 else "in", _counterparty_hint(t.description, db_last4),
             t.coa_code if re.fullmatch(r"\d{4}", t.coa_code or "") else "-")
            for t in uncounted]


def _uncounted_lines(head: str, rows: list[tuple], un: Decimal) -> list[str]:
    out = []
    sums = {}
    for name in CLASSES:
        amounts = [r[1] for r in rows if r[0] == name]
        total = sums[name] = sum(amounts, ZERO)
        out.append(f"{head} uncounted class={name} n={len(amounts)} sign={_sign(total)} "
                   f"share={_bucket(total, un) if total else 'lt1'} "
                   f"eq_unexplained={_explains(total, un)}")
    unpaired = [r for r in rows if r[0] == "transfer_unpaired"]
    out += [
        f"{head} unpaired_transfers_eq_unexplained="
        f"{abs(un) > 1 and abs(sums['transfer_unpaired'] - un) <= 1}",
        f"{head} transfer_paired_net_zero={abs(sums['transfer_paired']) <= 1}",
    ]
    out += [f"{head} unpaired direction={d} n={sum(r[2] == d for r in unpaired)}"
            for d in ("out", "in")]
    out += [f"{head} unpaired counterparty_hint={h} n={sum(r[3] == h for r in unpaired)}"
            for h in HINTS]
    # Balance-sheet-coded rows: which COA codes (codes and counts only).
    for code in sorted({r[4] for r in rows if len(r) > 4 and r[0] in ("1xxx", "2xxx")}):
        mine = [r for r in rows if len(r) > 4 and r[4] == code and r[0] in ("1xxx", "2xxx")]
        out.append(f"{head} uncounted code={code} n={len(mine)} "
                   f"out={sum(r[2] == 'out' for r in mine)} in={sum(r[2] == 'in' for r in mine)}")
    return out


def _month_no(period: str) -> int:
    return int(period[:4]) * 12 + int(period[5:7])


def _gap_spans(fy: int, missing: list[int], snap_periods) -> tuple[list[tuple[str, str]], int]:
    """(last snapshot before, first snapshot after) per gap, plus the count of unbounded gaps."""
    runs: list[list[int]] = []
    for m in sorted(missing):
        if runs and m == runs[-1][-1] + 1:
            runs[-1].append(m)
        else:
            runs.append([m])
    spans: list[tuple[str, str]] = []
    unbounded = 0
    for run in runs:
        before = [p for p in snap_periods if p < f"{fy}-{run[0]:02d}"]
        after = [p for p in snap_periods if p > f"{fy}-{run[-1]:02d}"]
        if not before or not after:
            unbounded += 1
        elif (max(before), min(after)) not in spans:
            spans.append((max(before), min(after)))
    return spans, unbounded


def format_lines(fy: int, facts: dict, label: str = "") -> list[str]:
    head = f"FY{int(fy)} equity-diag:" + (f" {label}" if label else "")
    comp = facts.get("comp")
    if comp is None:
        return [f"{head} status=not_applicable"]
    un = comp["unexplained"]
    method = comp["unrealised_method"]
    out = [f"{head} unexplained_sign={_sign(un)} within_1={abs(un) <= 1} "
           f"unrealised_method={method if method in METHODS else 'other'}"]
    out += [f"{head} component={name} sign={_sign(comp[name])} "
            f"eq_unexplained={_explains(comp[name], un)}" for name in COMPONENTS]
    out += [f"{head} account={i} type={a['type']} "
            f"terminal_period_is_year_end={bool(a['terminal'])} "
            f"missing_months={int(a['missing'])} txn_months={int(a['txn_months'])}"
            for i, a in enumerate(facts["accounts"], 1)]
    flags = (
        ("unexplained_eq_missing_month_activity", _explains(facts["missing_residual"], un)),
        ("unexplained_eq_unrealised", _explains(comp["unrealised_market_movement"], un)),
        ("unexplained_eq_cash_residual", _explains(facts["cash_residual"], un)),
        ("unexplained_eq_nonbucket_rows", _explains(facts["nonbucket_rows"], un)),
        ("opening_equity_from_prior_close", bool(facts["opening_from_close"])),
        ("ni_matches_1065_book_income", bool(facts["ni_matches"])),
    )
    out += [f"{head} {name}={value}" for name, value in flags]
    out += [
        f"{head} brokerage_gaps_bounded={int(facts['gaps_bounded'])} "
        f"brokerage_gaps_unbounded={int(facts['gaps_unbounded'])}",
        f"{head} unexplained_eq_brokerage_gap_residual="
        f"{_explains(facts['brokerage_gap_residual'], un)}",
        f"{head} unexplained_vs_unrealised_pct="
        f"{_bucket(un, comp['unrealised_market_movement'])}",
        f"{head} unexplained_vs_closing_pct={_bucket(un, comp['closing_equity'])}",
    ]
    out += [f"{head} account={i} unrealised_cost_basis_available={bool(a['cost_basis'])}"
            for i, a in enumerate(facts["accounts"], 1) if "cost_basis" in a]
    out += _decomposition_lines(head, facts, un)
    if "uncounted" in facts:
        out += _uncounted_lines(head, facts["uncounted"], un)
    return out


def _gather(fy: int) -> dict:
    """Facts for ``format_lines``; reads whatever database FI_DB_PATH points at."""
    from ledger_agent.core import api
    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder
    from ledger_agent.core.accounting.period_coverage import compute_period_coverage
    from ledger_agent.core.accounting.self_audit import check_income_consistency
    from ledger_agent.core.accounting.wash_sale import disallowed_by_term
    from ledger_agent.core.database import (
        AccountRepo,
        PositionRepo,
        SnapshotRepo,
        TransactionRepo,
        get_conn,
    )
    from ledger_agent.core.models import AccountType

    entity, periods = api._entity_and_periods(fy)
    last = (api._best_snapshot_period(fy) or periods[-1]) if periods else None
    bs = (BalanceSheetBuilder(entity.id, last, pl_periods=periods).build()
          if periods else None)
    comp, _reason = api._equity_rollforward_components(fy, bs)
    if comp is None:
        return {"comp": None}
    prior = api._best_snapshot_period(fy - 1)
    txns = api._transactions_for_year(fy)
    missing = compute_period_coverage(entity.id, fy).missing
    snaps = SnapshotRepo.list_for_entity(entity.id)

    accounts = []
    brokerage_gap_residual = ZERO
    gaps_bounded = gaps_unbounded = 0
    missing_residual = cash_residual = nonbucket = uncounted = ZERO
    uncounted_txns: list = []

    def nav(snap) -> Decimal:
        if snap is None:
            return ZERO
        return ((snap.gross_asset_value or snap.ending_balance)
                + (snap.margin_balance or ZERO))
    for acct in AccountRepo.list_for_entity(entity.id):
        own = [t for t in txns if t.account_id == acct.id]
        year_snaps = sorted(s.statement_period for s in snaps
                            if s.account_id == acct.id
                            and s.statement_period.startswith(f"{fy}-"))
        n_missing = len(missing.get(acct.id, []))
        accounts.append({
            "type": acct.account_type.value,
            "terminal": bool(year_snaps) and year_snaps[-1] == f"{fy}-12",
            "missing": n_missing,
            "txn_months": len({t.statement_period for t in own}),
        })
        # Decomposition: balance change (as the balance sheet signs it) minus every row
        # of the year, minus (brokerage only) this account's unrealised movement.
        first = next((s for s in snaps if s.account_id == acct.id
                      and s.statement_period == prior), None)
        final = next((s for s in snaps if s.account_id == acct.id
                      and s.statement_period == last), None)
        if acct.account_type in (AccountType.BROKERAGE, AccountType.MARGIN):
            delta = nav(final) - nav(first)
        elif acct.account_type in (AccountType.CHECKING, AccountType.SAVINGS):
            delta = ((final.ending_balance if final else ZERO)
                     - (first.ending_balance if first else ZERO))
        elif acct.account_type == AccountType.CREDIT_CARD:
            delta = (max(first.ending_balance, ZERO) if first else ZERO) - (
                max(final.ending_balance, ZERO) if final else ZERO)
        else:
            delta = ZERO
        buckets: dict[str, Decimal] = {}
        row_total = ZERO
        for t in own:
            amount, code = Decimal(str(t.amount)), t.coa_code or ""
            row_total += amount
            name = _row_bucket(code, t.is_transfer)
            buckets[name] = buckets.get(name, ZERO) + amount
            if not (code in ("3010", "3040")
                    or (not t.is_transfer and code.startswith(("4", "5")))):
                uncounted += amount
                uncounted_txns.append(t)
        accounts[-1].update(delta=delta, buckets=buckets, residual=delta - row_total)
        if acct.account_type in (AccountType.BROKERAGE, AccountType.MARGIN):
            by_period = {s.statement_period: s for s in snaps if s.account_id == acct.id}
            s0, s1 = by_period.get(prior), by_period.get(last)
            pos0 = PositionRepo.list_for_period(acct.id, prior) if s0 else []
            pos1 = PositionRepo.list_for_period(acct.id, last) if s1 else []
            both = pos0 + pos1
            has_cost = bool(both) and all(p.cost_basis is not None for p in both)
            accounts[-1]["cost_basis"] = has_cost

            # This account's year movement, computed as api._unrealised_market_movement does.
            if has_cost:
                year_move = (sum((p.market_value - p.cost_basis for p in pos1), ZERO)
                             - sum((p.market_value - p.cost_basis for p in pos0), ZERO))
            elif s0 or s1:
                year_move = nav(s1) - nav(s0) - sum((Decimal(str(t.amount)) for t in own), ZERO)
            else:
                year_move = ZERO
            accounts[-1]["residual"] -= year_move
            spans, unbounded = _gap_spans(fy, missing.get(acct.id, []), by_period)
            gaps_bounded += len(spans)
            gaps_unbounded += unbounded
            for a, b in spans:
                between = [p for p in (f"{y}-{m:02d}" for y in range(int(a[:4]), int(b[:4]) + 1)
                                       for m in range(1, 13)) if a < p <= b]
                rows_between = TransactionRepo.list_for_periods(between, account_ids=[acct.id])
                share = (year_move * (_month_no(b) - _month_no(a))
                         / max(1, _month_no(last) - _month_no(prior)))
                brokerage_gap_residual += (
                    nav(by_period[b]) - nav(by_period[a])
                    - sum((Decimal(str(t.amount)) for t in rows_between), ZERO) - share)
            continue
        if acct.account_type not in (AccountType.CHECKING, AccountType.SAVINGS):
            continue
        # Balance change that the year's rows do not explain (missing snapshot = 0,
        # as the balance sheet treats it).
        start = SnapshotRepo.get(acct.id, prior)
        end = SnapshotRepo.get(acct.id, last)
        rows = [t for t in own if t.statement_period <= last]
        residual = ((end.ending_balance if end else ZERO)
                    - (start.ending_balance if start else ZERO)
                    - sum((Decimal(str(t.amount)) for t in rows), ZERO))
        cash_residual += residual
        if n_missing:
            missing_residual += residual
        # Rows that move cash but feed no roll-forward component.
        for t in rows:
            code = t.coa_code or ""
            if t.is_transfer or not (code.startswith(("4", "5")) or code in ("3010", "3040")):
                nonbucket += Decimal(str(t.amount))

    close = BalanceSheetBuilder(entity.id, f"{fy - 1}-12").build()
    opening_from_close = bool(close.coverage["consumed_snapshots"]) and abs(
        close.total_assets - close.total_liabilities - comp["opening_equity"]) <= 1

    f1065 = api.generate_form_1065(fy, allow_partial=True)
    wash = sum(disallowed_by_term(entity_id=entity.id, fiscal_year=fy), ZERO)
    ni_matches = check_income_consistency(bs, f1065, wash_sale_disallowed=wash).status == "pass"

    with get_conn() as conn:
        masks = [r[0] or "" for r in conn.execute("SELECT account_number_masked FROM accounts")]
    db_last4 = {d[-4:] for d in (re.sub(r"\D", "", m) for m in masks) if len(d) >= 4}

    return {"uncounted": _classify_uncounted(txns, uncounted_txns, db_last4),
            "comp": comp, "accounts": accounts, "missing_residual": missing_residual,
            "cash_residual": cash_residual, "nonbucket_rows": nonbucket,
            "uncounted_rows": uncounted,
            "brokerage_gap_residual": brokerage_gap_residual,
            "gaps_bounded": gaps_bounded, "gaps_unbounded": gaps_unbounded,
            "opening_from_close": opening_from_close, "ni_matches": ni_matches}


def _copy_lines(fy: int, source: Path, pdf_roots: tuple, lines: list[str],
                step: list[str]) -> None:
    """Append the lines for a temp copy of ``source`` (only read).  With ``pdf_roots`` the
    copy is re-imported first, measured, then transfer-paired (C-25) and measured again.
    ``step[0]`` names the variant in progress, for the caller's error line."""
    from ledger_agent.core import api

    previous_env = os.environ.get("FI_DB_PATH")
    try:
        with tempfile.TemporaryDirectory(prefix="r18_diag_") as tmp:
            copy = Path(tmp) / "diag.db"
            api._sqlite_copy(source, copy)
            if pdf_roots:
                api.reimport_statements(list(pdf_roots), dry_run=False, db_path=copy,
                                        backup_dir=Path(tmp) / "bak")
            os.environ["FI_DB_PATH"] = str(copy)
            lines += format_lines(fy, _gather(fy), step[0])
            if not pdf_roots:
                return
            step[0] = "after_reimport_paired"
            entity, _periods = api._entity_and_periods(fy)
            flagged = api._confirm_transfer_candidates(entity.id)
            lines.append(f"FY{int(fy)} equity-diag: {step[0]} newly_flagged={int(flagged)}")
            lines += format_lines(fy, _gather(fy), step[0])
    finally:
        if previous_env is None:
            os.environ.pop("FI_DB_PATH", None)
        else:
            os.environ["FI_DB_PATH"] = previous_env


def diagnose(db_path, fiscal_year: int, pdf_roots=()) -> list[str]:
    """Structure-only lines for one year; with ``pdf_roots`` also for a re-imported copy
    (``after_reimport``) and the same copy after pairing (``after_reimport_paired``)."""
    from ledger_agent.core.database import _resolve_db_path

    source = Path(_resolve_db_path(Path(db_path) if db_path else None))
    previous_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        lines: list[str] = []
        _copy_lines(fiscal_year, source, (), lines, [""])
        if pdf_roots:
            step = ["after_reimport"]
            try:
                _copy_lines(fiscal_year, source, tuple(pdf_roots), lines, step)
            except Exception as exc:  # noqa: BLE001 - report the type only
                lines.append(f"FY{int(fiscal_year)} equity-diag: {step[0]} "
                             f"unavailable ({type(exc).__name__})")
    finally:
        logging.disable(previous_disable)
    return lines
