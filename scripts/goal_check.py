#!/usr/bin/env python3
"""
scripts/goal_check.py  –  safe "re-check all around" of the goal against the real data.

Prints ONLY status words, check names and booleans: never amounts, names, descriptions,
account numbers or ids.  Safe by construction (2026-12-03 incident: app log records carried
real figures into a reviewer's context):
  * all logging is disabled before the core is imported;
  * stdout/stderr are swallowed while core code runs; only this script's own lines print;
  * the real DB is opened by the core's normal read paths (no writes besides the audit log
    under data/, which every core call already writes).

Usage:
  python scripts/goal_check.py                 # current and previous fiscal year
  python scripts/goal_check.py 2025 2026       # specific years
  python scripts/goal_check.py --transfers 2025
  python scripts/goal_check.py --tieout 2025               # R-01: read-only tie-out counts
  python scripts/goal_check.py --reclassify 2025 [--include-unversioned]
                                                           # C-20: DRY RUN only (no apply path)
  python scripts/goal_check.py --reimport-preview DIR          # R-15: dry run, counts only
  python scripts/goal_check.py --tieout-diag 2026          # R-12: structure-only break diagnostic
  python scripts/goal_check.py --owner-draws statements/   # C-08: temp-DB re-import counts
  python scripts/goal_check.py --warm-locator-cache [--pdf-root DIR ...]
                                                           # X-21: fill data/cache (counts only)

The three new modes force the local AI path (FI_AI_BACKEND=local, FI_AI_ESCALATE_UNMATCHED=0,
FI_AI_EGRESS_MODE=mock, overriding .env) and refuse (exit 2) if that cannot be confirmed.
Their output passes strict allowlists; anything else is dropped and only counted.
`.env` is loaded like the CLI does (CWD, then repo root; never overriding the environment).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import logging
import os
import re
import sys
from collections import Counter
from pathlib import Path

logging.disable(logging.CRITICAL)
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
SCRIPTS = Path(__file__).resolve().parent

# Strict allowlists (full-line matches only; COA codes, arrows, field words, integers).
_N = r"\d+"
CASH_CODED_ALLOW = tuple(re.compile(p) for p in (
    r"reclassify_cash_coded \(C-11\): DRY RUN, no writes",
    rf"balance-sheet coded, non-transfer rows: {_N}",
    rf"\d{{4}} -> (?:\d{{4}}|-): {_N}",
    rf"skipped \([a-z0-9_ /-]{{1,60}}\): {_N}",
    rf"would change: {_N}",
))
RECLASSIFY_ALLOW = tuple(re.compile(p) for p in (
    r"reclassify_existing \(C-20\): DRY RUN, no writes",
    rf"rows in scope: {_N}",
    rf"skipped \(manual / unstamped\): {_N}",
    rf"kept \(transfer with opposite leg\): {_N}",
    rf"kept \(would demote to review\): {_N}",
    rf"kept-demote (?:\d{{4}}|-)->(?:\d{{4}}|-): {_N}",
    r"skipped split: not available \(schema cannot tell person-coded from parser-coded rows\)",
    rf"audit after: status=(?:pass|warn|fail) "
    rf"transfer_matching=(?:pass|warn|fail|not_applicable|absent) unmatched_legs={_N}",
    rf"(?:\d{{4}}|-)->(?:\d{{4}}|-): {_N}",
    rf"is_transfer true->false: {_N}",
    rf"is_transfer false->true: {_N}",
    rf"tags changed: {_N}",
    rf"post_import: confirmed={_N}, linked={_N}, reconciled={_N}, unmatched={_N}",
    rf"would change: {_N}",
))
REIMPORT_ALLOW = tuple(re.compile(p) for p in (
    r"reimport_statements \(R-15\): DRY RUN, no writes",
    rf"statement {_N}: status=(?:ok|not_imported|no_parser|parse_error) "
    rf"parser=(?:unknown|[A-Za-z0-9_.-]{{1,60}}) period=(?:unknown|\d{{4}}-\d{{2}}) "
    rf"removed={_N} added={_N} codes_restored={_N} codes_restored_fallback={_N} "
    rf"unmatched_old={_N} unmatched_new={_N} lost_specific={_N} "
    r"tieout_before=(?:true|false|n/a) tieout_after=(?:true|false|n/a)",
    rf"totals: removed={_N} added={_N} codes_restored={_N} codes_restored_fallback={_N} "
    rf"unmatched_old={_N} unmatched_new={_N} lost_specific={_N}",
))
OWNER_DRAW_ALLOW = tuple(re.compile(p) for p in (
    rf"statements imported={_N} skipped={_N} failed={_N}",
    rf"(?:outgoing_brokerage_transfers|reference_an_account|matched_owner_draw_list"
    rf"|tagged_owner_draw_candidate)={_N}",
))
_SAFE_TYPE = re.compile(r"[a-z_]{1,30}")
_SAFE_PERIOD = re.compile(r"\d{4}-\d{2}")
_SAFE_PARSER = re.compile(r"[A-Za-z0-9_.,-]{1,80}")


def _load_dotenv(repo_root: Path = REPO) -> None:
    """Load ``.env`` like the CLI (CWD first, then repo root); never override the environment."""
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    cwd_env = find_dotenv(usecwd=True)
    if cwd_env:
        load_dotenv(cwd_env, override=False)
    repo_env = Path(repo_root) / ".env"
    if repo_env.is_file():
        load_dotenv(repo_env, override=False)


def _force_local_ai() -> bool:
    """Force the local AI path before the core is imported; True only if confirmed after."""
    os.environ["FI_AI_BACKEND"] = "local"
    os.environ["FI_AI_ESCALATE_UNMATCHED"] = "0"
    os.environ["FI_AI_EGRESS_MODE"] = "mock"
    with _silenced():
        from ledger_agent.core import config as cfg
    return cfg.AI_BACKEND == "local" and cfg.AI_EGRESS_MODE == "mock"


def _allow(lines, patterns) -> tuple[list[str], int]:
    """Keep only lines fully matching an allowlist pattern; return (kept, dropped_count)."""
    kept: list[str] = []
    dropped = 0
    for raw in lines:
        line = raw.strip()
        if line and any(p.fullmatch(line) for p in patterns):
            kept.append(line)
        elif line:
            dropped += 1
    return kept, dropped


def _load_script(name: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"_owner_{name}", SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


@contextlib.contextmanager
def _silenced():
    """Swallow anything core code prints or logs while it runs."""
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        yield


_CODE_MOVE = re.compile(r"(?:kept-demote )?(?:\d{4}|-)->")
_UNCOUNTED_CLASS = re.compile(r"[0-9a-z_]{1,30}")


def _audit_lines(api, fy: int) -> list[str]:
    try:
        with _silenced():
            r = api.audit_year(fy)
    except Exception as exc:  # noqa: BLE001 — report the type only
        return [f"FY{fy} audit: unavailable ({type(exc).__name__})"]
    checks = ", ".join(f"{c['name']}={c['status']}" for c in r.get("checks", []))
    return [f"FY{fy} audit: {r.get('status')} | {checks}", *_equity_lines(r, fy)]


def _equity_lines(report: dict, fy: int) -> list[str]:
    """R-20: what the equity_rollforward warn says explains it (class names, row counts)."""
    eq = next((c for c in report.get("checks", []) if c.get("name") == "equity_rollforward"),
              None)
    if not eq or eq.get("status") != "warn" or not eq.get("details"):
        return []
    head = eq["details"][0]
    if "explained_by_uncounted" not in head:
        return []
    classes = [f"{d['class']}:{int(d['rows'])}" for d in eq["details"][1:]
               if d.get("kind") == "uncounted" and _UNCOUNTED_CLASS.fullmatch(str(d.get("class")))]
    return [f"FY{fy} equity: explained_by_uncounted={bool(head['explained_by_uncounted'])} "
            f"classes={','.join(classes) or 'none'}"]


def _lines_tie(api, fy: int) -> str:
    from decimal import Decimal

    try:
        with _silenced():
            f = api.generate_form_1065(fy, allow_partial=True)
    except Exception as exc:  # noqa: BLE001
        return f"FY{fy} form1065: unavailable ({type(exc).__name__})"
    lines = {k: Decimal(str(v)) for k, v in (f.deduction_lines or {}).items()}
    detail = sum((Decimal(str(v)) for v in (f.other_deductions_detail or {}).values()),
                 Decimal("0"))
    tie = sum(lines.values(), Decimal("0")) == Decimal(str(f.total_deductions))
    other = detail == lines.get("20_other_deductions", Decimal("0"))
    return (f"FY{fy} form1065: lines tie to total deductions={tie}; "
            f"line-20 detail ties={other}; provisional={bool(getattr(f, 'provisional', False))}")


_PERIOD_OK = re.compile(r"\d{4}-\d{2}")


def _balance_line(api, fy: int) -> str:
    from decimal import Decimal

    try:
        with _silenced():
            bs = api.generate_balance_sheet(fy)
        gap = Decimal(str(bs.total_assets)) - (
            Decimal(str(bs.total_liabilities)) + Decimal(str(bs.total_equity)))
        return f"FY{fy} balance sheet: balances={abs(gap) <= Decimal('1')}"
    except Exception as exc:  # noqa: BLE001 - report the type only
        return f"FY{fy} balance sheet: unavailable ({type(exc).__name__})"


def _not_imported_yet(api, fy: int) -> list[int]:
    """Months after the latest statement of any account (December, early in January)."""
    try:
        with _silenced():
            from ledger_agent.core.accounting.period_coverage import compute_period_coverage
            covered = compute_period_coverage(api._entity_and_periods(fy)[0].id, fy).covered
        return list(range(max(max(ms) for ms in covered.values()) + 1, 13))
    except Exception:  # noqa: BLE001 - unknown: the caller keeps the calendar rule
        return []


def _tax_line(api, fy: int, today: dt.date | None = None) -> str:
    try:
        with _silenced():
            est = api.pte_estimate(fy)
        full = getattr(est, "basis", "") == "full_year"
        through = _safe(_PERIOD_OK, getattr(est, "through_period", None) or f"{fy}-12")
        complete = not getattr(est, "missing_statements", None)
        year_over = fy < (today or dt.date.today()).year
        matches = (not full) == (not complete or not year_over
                                 or bool(_not_imported_yet(api, fy)))
        return (f"FY{fy} tax: basis={'full_year' if full else 'qtd'} through={through} "
                f"coverage_complete={complete} basis_matches_coverage={matches}")
    except Exception as exc:  # noqa: BLE001
        return f"FY{fy} tax: unavailable ({type(exc).__name__})"


def _gap_lines(api, fy: int) -> list[str]:
    """G-05: the statements to request, from the core's own period coverage.

    Account type and parser id only.  Coverage is computed directly (not via pte_estimate,
    which raises when January is missing - the case where the list matters most).
    """
    try:
        with _silenced():
            from ledger_agent.core.accounting.period_coverage import compute_period_coverage
            from ledger_agent.core.database import get_conn

            entity, periods = api._entity_and_periods(fy)
            if not periods:
                return [f"FY{fy} missing statements: unavailable (no data)"]
            cov = compute_period_coverage(entity.id, fy)
            with get_conn() as conn:
                types = dict(conn.execute(
                    "SELECT id, account_type FROM accounts WHERE entity_id = ?",
                    (entity.id,)).fetchall())
                parsers: dict[str, set[str]] = {}
                for acct, parser_id in conn.execute(
                        "SELECT account_id, parser_id FROM imported_statements").fetchall():
                    parsers.setdefault(acct, set()).add(str(parser_id))
    except Exception as exc:  # noqa: BLE001 - report the type only
        return [f"FY{fy} missing statements: unavailable ({type(exc).__name__})"]
    gaps = sorted(
        (_safe(_SAFE_TYPE, types.get(acct)),
         _safe(_SAFE_PARSER, ",".join(sorted(parsers.get(acct, ())))),
         sorted(months))
        for acct, months in cov.missing.items() if months)
    if not gaps:
        later = _not_imported_yet(api, fy)
        return [f"FY{fy} missing statements: none"] + (
            [f"FY{fy} not imported yet: from {fy}-{later[0]:02d}"] if later else [])
    out = [f"FY{fy} missing statements: account_type={kind} parser={parser} "
           f"periods={','.join(f'{fy}-{m:02d}' for m in months)}"
           for kind, parser, months in gaps]
    # The first incomplete month is what stops `through` from advancing.
    first = cov.complete_through_month + 1
    limiting = sorted({_safe(_SAFE_TYPE, types.get(acct))
                       for acct, months in cov.missing.items() if first in months})
    out += [f"FY{fy} tax: through_limited_by={kind} {fy}-{first:02d}" for kind in limiting]
    return out


def _coding_bucket(code: str) -> str:
    from ledger_agent.core.accounting import pnl

    code = (code or "").strip()
    if not code:
        return "unclassified"
    if code == "9000":
        return "transfers"
    if code == "9999":
        return "suspense"
    if code == "5999":
        return "review"
    if code in pnl.STCG_GAIN | pnl.STCG_LOSS | pnl.LTCG_CODES:
        return "trades"
    if code in pnl.EQUITY_DRAW_CODES or code == "3040":
        return "owner_draws"
    if code == "5021":
        return "payroll"
    if code == "5040":
        return "payroll_tax"  # D14: payroll-tax deposits, shown apart from wages
    if code in ("5045", "5055"):
        return "taxes"
    if code.startswith("4"):
        return "revenue"
    if code.startswith("5"):
        return "opex"
    return "other"


def _coding_line(fy: int) -> str:
    keys = ("transfers", "trades", "opex", "payroll", "payroll_tax", "taxes", "owner_draws",
            "revenue", "review", "suspense", "unclassified")
    try:
        with _silenced():
            from ledger_agent.core.database import get_conn

            with get_conn() as conn:
                rows = conn.execute(
                    "SELECT coa_code, classifier_version FROM transactions "
                    "WHERE statement_period LIKE ?", (f"{fy}-%",)).fetchall()
            counts = dict.fromkeys(keys, 0)
            stamped = 0
            for code, ver in rows:
                b = _coding_bucket(code)
                if b in counts:
                    counts[b] += 1
                if ver:
                    stamped += 1
        pct = (100 * stamped // len(rows)) if rows else 0
        body = " ".join(f"{k}={counts[k]}" for k in keys)
        return f"FY{fy} coding: transactions={len(rows)} {body} auto_coded_pct={pct}"
    except Exception as exc:  # noqa: BLE001
        return f"FY{fy} coding: unavailable ({type(exc).__name__})"


def _transfer_triage(api, fy: int) -> list[str]:
    """Counts-only triage of the self-audit's unmatched transfer legs for *fy*.

    For each unmatched leg: direction, account type, whether it sits within 7 days of the
    year boundary, and whether an opposite-amount leg (same absolute amount, ±5 days) exists
    (a) in the same entity but NOT flagged as a transfer (unconfirmed candidate / classification),
    (b) in another entity (cross-entity: not an internal transfer by design), or
    (c) only outside the fiscal year (year-boundary pairing).  Prints counts, never values.
    """
    import sqlite3
    from datetime import date
    from decimal import Decimal

    from ledger_agent.core.database import _resolve_db_path

    with _silenced():
        r = api.audit_year(fy)
    chk = next((c for c in r.get("checks", []) if c["name"] == "transfer_matching"), None)
    legs = [d for d in (chk or {}).get("details", []) if d.get("kind") == "unmatched"]
    rev = sum(1 for d in (chk or {}).get("details", []) if d.get("kind") == "same_account_reversal")
    rev_line = [f"FY{fy} transfers: same-account reversal pairs (C-27)={rev}"] if rev else []
    if not legs:
        return [f"FY{fy} transfers: unmatched legs=0", *rev_line]
    db = _resolve_db_path(None).resolve()
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
    try:
        acct = {a: (e, t) for a, e, t in con.execute(
            "SELECT id, entity_id, account_type FROM accounts")}
        rows = con.execute(
            "SELECT account_id, date, amount, is_transfer FROM transactions").fetchall()
    finally:
        con.close()

    def _d(s: str) -> date:
        return date.fromisoformat(str(s)[:10])

    missing: dict = {}  # account id -> months without a statement (same fiscal year)
    try:
        with _silenced():
            from ledger_agent.core.accounting.period_coverage import compute_period_coverage

            for e_id in {e for e, _t in acct.values()}:
                missing.update(compute_period_coverage(e_id, fy).missing)
    except Exception:  # noqa: BLE001 - the extra split is informational
        missing = {}

    def _in_missing_month(a_id: str, ent: str, when: date) -> bool:
        months = {(when + dt.timedelta(days=k)).month for k in (-5, 0, 5)
                  if (when + dt.timedelta(days=k)).year == fy}
        return any(months & set(m) for o, m in missing.items()
                   if o != a_id and acct.get(o, ("?", "?"))[0] == ent)

    c: Counter[str] = Counter()
    for leg in legs:
        amt, when = Decimal(leg["amount"]), _d(leg["date"])
        ent, typ = acct.get(leg["account_id"], ("?", "?"))
        c[f"direction={'out' if amt < 0 else 'in'} account_type={typ}"] += 1
        if (when - date(fy, 1, 1)).days < 7 or (date(fy, 12, 31) - when).days < 7:
            c["near year boundary (7 days)"] += 1
        same_unflagged = other_entity = outside_year = same_account = same_acct_flag = False
        for a_id, d_s, a_amt, is_x in rows:
            if Decimal(str(a_amt)) != -amt:
                continue
            od = _d(d_s)
            if abs((od - when).days) > 5:
                continue
            if a_id == leg["account_id"]:
                same_account = True  # any same-account opposite row (may be paired already)
                same_acct_flag = same_acct_flag or bool(is_x)
                continue
            o_ent = acct.get(a_id, ("?", "?"))[0]
            if od.year != fy:
                outside_year = True
            elif o_ent != ent:
                other_entity = True
            elif not is_x:
                same_unflagged = True
        c["opposite leg in same entity, not flagged as transfer"] += same_unflagged
        c["opposite leg only in another entity"] += other_entity and not same_unflagged
        c["opposite leg only outside the fiscal year"] += outside_year and not (
            same_unflagged or other_entity)
        none_found = not (same_unflagged or other_entity or outside_year)
        c["no opposite leg anywhere (external / missing statement)"] += none_found
        c["no opposite leg, near a month another own account has no statement"] += (
            none_found and _in_missing_month(leg["account_id"], ent, when))
        c["no opposite leg elsewhere, but one in the same account (maybe paired already)"] += (
            none_found and same_account)
        c["no opposite leg elsewhere, same-account leg also flagged as a transfer"] += (
            none_found and same_acct_flag)
        c["no opposite leg elsewhere, same-account opposite is itself unmatched"] += (
            none_found and any(
                o is not leg and o["account_id"] == leg["account_id"]
                and Decimal(o["amount"]) == -amt and abs((_d(o["date"]) - when).days) <= 5
                for o in legs))
    out = [f"FY{fy} transfers: unmatched legs={len(legs)}", *rev_line]
    out += [f"FY{fy} transfers: {k}: {v}" for k, v in sorted(c.items()) if v]
    return out


def _safe(pattern, value, default: str = "?") -> str:
    return str(value) if pattern.fullmatch(str(value)) else default


def _tieout_lines(fy: int) -> list[str]:
    try:
        with _silenced():
            from ledger_agent.core.database import _resolve_db_path

            tie = _load_script("tieout_report")
            breaks, counts = tie.find_breaks(_resolve_db_path(None), fy)
    except Exception as exc:  # noqa: BLE001
        return [f"FY{fy} tieout: unavailable ({type(exc).__name__})"]
    out = [f"FY{fy} tieout: checked={int(counts['checked'])} ties={int(counts['ties'])} "
           f"breaks={int(counts['breaks'])}"]
    for b in breaks:
        out.append(
            f"FY{fy} tieout break: account_type={_safe(_SAFE_TYPE, b['account_type'])} "
            f"period={_safe(_SAFE_PERIOD, b['period'])} "
            f"parser={_safe(_SAFE_PARSER, b['parser_id'])} txns={int(b['txn_count'])} "
            f"sign={'+' if b['sign'] == '+' else '-'}")
    return out


_DIAG_LINE = re.compile(r"[A-Za-z0-9_=?:()., \[\]-]{1,200}")


def _tieout_diag_lines(fy: int, parser_id: str = "bank_x4_checking",
                       pdf_roots: tuple = ()) -> list[str]:
    """R-12: structure-only per-statement diagnostic; lines are re-checked against a charset."""
    try:
        with _silenced():
            from ledger_agent.core.database import _resolve_db_path

            diag = _load_script("tieout_diag")
            lines = diag.diagnose(_resolve_db_path(None), fy, parser_id,
                                  tuple(pdf_roots))
    except Exception as exc:  # noqa: BLE001
        return [f"FY{fy} tieout-diag: unavailable ({type(exc).__name__})"]
    kept = [ln for ln in lines if _DIAG_LINE.fullmatch(ln)]
    return kept + ([f"FY{fy} tieout-diag: dropped={len(lines) - len(kept)}"]
                   if len(kept) != len(lines) else [])


# 2026-12-26: structure-only diagnostics, one script per name: scripts/<name>_diag.py with
# ``diagnose(db_path, fiscal_year, pdf_roots) -> list[str]`` (counts, booleans, class words).
_DIAG_SCRIPTS = ("equity", "coding", "trade_term", "unparsed")


def _named_diag_lines(name: str, fy: int, pdf_roots: tuple = ()) -> list[str]:
    """Run scripts/<name>_diag.py; its lines are re-checked against the same charset."""
    if name not in _DIAG_SCRIPTS:
        return ["diag: unknown name (allowed: " + " ".join(_DIAG_SCRIPTS) + ")"]
    try:
        with _silenced():
            from ledger_agent.core.database import _resolve_db_path

            mod = _load_script(f"{name}_diag")
            lines = mod.diagnose(_resolve_db_path(None), fy, tuple(pdf_roots))
    except Exception as exc:  # noqa: BLE001
        return [f"FY{fy} {name}-diag: unavailable ({type(exc).__name__})"]
    kept = [ln for ln in lines if _DIAG_LINE.fullmatch(ln)]
    return kept + ([f"FY{fy} {name}-diag: dropped={len(lines) - len(kept)}"]
                   if len(kept) != len(lines) else [])


def _reclassify_lines(fy: int, include_unversioned: bool) -> list[str]:
    """DRY RUN only: the apply path is never reachable from here."""
    try:
        with _silenced():
            from ledger_agent.core import api
            from ledger_agent.core.database import _resolve_db_path

            rec = _load_script("reclassify_existing")
            res = api.reclassify_existing(
                fiscal_year=fy, apply=False, db_path=_resolve_db_path(None),
                include_unversioned=include_unversioned)
            text = rec.format_report(res)
    except Exception as exc:  # noqa: BLE001
        return [f"FY{fy} reclassify: unavailable ({type(exc).__name__})"]
    kept, dropped = _allow(text.splitlines(), RECLASSIFY_ALLOW)
    return [f"FY{fy} reclassify: {k}" for k in kept] + [f"FY{fy} reclassify: dropped={dropped}"]


def _cash_coded_lines() -> list[str]:
    """D8 / C-11 dry run (the DB is opened read-only; local rules, throw-away memory)."""
    try:
        with _silenced():
            from ledger_agent.core.database import _resolve_db_path

            mod = _load_script("reclassify_cash_coded")
            plan = mod.run(_resolve_db_path(None), apply=False)
            text = mod.format_report(plan, applied=False)
    except Exception as exc:  # noqa: BLE001
        return [f"cash-coded: unavailable ({type(exc).__name__})"]
    kept, dropped = _allow(text.splitlines(), CASH_CODED_ALLOW)
    return [f"cash-coded: {k}" for k in kept] + [f"cash-coded: dropped={dropped}"]


def _reimport_preview_lines(path: str) -> list[str]:
    """DRY RUN only: the apply path is never reachable from here."""
    folder = Path(path).expanduser()
    if not folder.is_dir():
        return ["reimport-preview: statements folder not found"]
    try:
        with _silenced():
            from ledger_agent.core import api
            from ledger_agent.core.database import _resolve_db_path

            rep = _load_script("reimport_statements")
            res = api.reimport_statements(
                [folder], dry_run=True, db_path=_resolve_db_path(None))
            text = rep.format_report(res)
    except Exception as exc:  # noqa: BLE001
        return [f"reimport-preview: unavailable ({type(exc).__name__})"]
    kept, dropped = _allow(text.splitlines(), REIMPORT_ALLOW)
    out = [f"reimport-preview: {k}" for k in kept] + [f"reimport-preview: dropped={dropped}"]
    out.append(  # C-26 counts, built from ints only
        f"reimport-preview: trade_terms_refreshed="
        f"{int(res.get('totals', {}).get('trade_terms_refreshed', 0))} "
        f"trade_term_unknown_after={int(res.get('trade_term_unknown_after') or 0)}")
    years = sorted({int(s["period"][:4]) for s in res.get("statements", [])
                    if s.get("status") == "ok" and str(s.get("period", ""))[:4].isdigit()})
    return out + _reimport_audit_after_lines(folder, years)


def _reimport_audit_after_lines(folder: Path, years: list[int]) -> list[str]:
    """R-16: audit each re-imported year on a TEMP COPY that has been re-imported (the
    real DB is only read; ``FI_DB_PATH`` is redirected and restored)."""
    if not years:
        return []
    import os
    import tempfile

    prev_env = os.environ.get("FI_DB_PATH")
    lines: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="r16_audit_") as tmp:
            with _silenced():
                from ledger_agent.core import api
                from ledger_agent.core.database import _resolve_db_path

                work = Path(tmp) / "preview.db"
                api._sqlite_copy(_resolve_db_path(None), work)
                api.reimport_statements([folder], dry_run=False, db_path=work,
                                        backup_dir=Path(tmp) / "bak")
                os.environ["FI_DB_PATH"] = str(work)
                for fy in years:
                    lines.extend(_audit_lines(api, fy))
                # The owner's next step (owner action 1): a reclassify dry run on the
                # re-imported copy, so the preview shows the end state of both steps.
                rec = _load_script("reclassify_existing")
                for fy in years:
                    res = api.reclassify_existing(fiscal_year=fy, apply=False, db_path=work)
                    kept, _ = _allow(rec.format_report(res).splitlines(), RECLASSIFY_ALLOW)
                    for k in kept:  # counts only; code transitions stay in --reclassify
                        if k.startswith("reclassify_existing") or _CODE_MOVE.match(k):
                            continue
                        k = k.replace("audit after: ", "end state: ", 1)
                        lines.append(f"FY{fy} then reclassify: {k}")
    except Exception as exc:  # noqa: BLE001 — report the type only
        return [f"reimport-preview: audit after unavailable ({type(exc).__name__})"]
    finally:
        if prev_env is None:
            os.environ.pop("FI_DB_PATH", None)
        else:
            os.environ["FI_DB_PATH"] = prev_env
    return [f"reimport-preview: {ln.replace(' audit: ', ' audit after: ', 1).replace(' equity: ', ' equity after: ', 1)}"
            for ln in lines]


def _owner_draw_lines(path: str) -> list[str]:
    folder = Path(path).expanduser()
    if not folder.is_dir():
        return ["owner-draws: statements folder not found"]
    buf = io.StringIO()
    try:
        with _silenced():
            _load_script("owner_draw_reimport_check").run(folder, out=buf)
    except Exception as exc:  # noqa: BLE001
        return [f"owner-draws: unavailable ({type(exc).__name__})"]
    kept, dropped = _allow(buf.getvalue().splitlines(), OWNER_DRAW_ALLOW)
    return [f"owner-draws: {k}" for k in kept] + [f"owner-draws: dropped={dropped}"]


_PREVIEW_REASONS = ("no_parser", "extract_error", "parse_error", "import_error")
_PREVIEW_LINE = tuple(re.compile(p) for p in (
    rf"import-preview: parsed={_N} skipped={_N} failed={_N}",
    rf"import-preview: new statements={_N}",
    r"import-preview: new account_type=[a-z_?]{1,30} period=(?:\d{4}-\d{2}|\?) "
    r"parser=(?:[A-Za-z0-9_.,-]{1,80}|\?)",
    rf"import-preview: failed by reason: (?:{'|'.join(_PREVIEW_REASONS)})={_N}",
    rf"import-preview: FY\d{{4}} missing months filled={_N}/{_N}",
))


def _failure_reason(path: Path) -> str:
    """Fixed-vocabulary reason word for a statement the import failed on."""
    try:
        import ledger_agent.core.parsers  # noqa: F401
        from ledger_agent.core.parsers.base import BaseStatementParser
        from ledger_agent.core.parsers.registry import ParserRegistry

        try:
            text = BaseStatementParser.extract_text(path)
        except Exception:  # noqa: BLE001
            return "extract_error"
        cls = ParserRegistry.detect(text)
        if cls is None:
            return "no_parser"
        try:
            cls().parse(path)
        except Exception:  # noqa: BLE001
            return "parse_error"
    except Exception:  # noqa: BLE001
        return "import_error"
    return "import_error"


def _ro_connect(path: Path):
    import sqlite3
    from urllib.parse import quote

    return sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)


def _statement_set(conn) -> set[tuple[str, str, str]]:
    rows = conn.execute(
        "SELECT a.account_type, i.statement_period, i.parser_id FROM imported_statements i"
        " JOIN accounts a ON a.id = i.account_id").fetchall()
    return {(str(t), str(p), str(r)) for t, p, r in rows}


def _real_missing(conn) -> dict[int, set[tuple[str, int]]]:
    """FY -> {(account_type, month)} the real DB's coverage says are missing (read-only)."""
    from ledger_agent.core import database
    from ledger_agent.core.accounting.period_coverage import compute_period_coverage

    @contextlib.contextmanager
    def _ro_conn(*_a, **_k):
        yield conn

    types = {r[0]: str(r[1]) for r in conn.execute("SELECT id, account_type FROM accounts")}
    entities = [r[0] for r in conn.execute("SELECT DISTINCT entity_id FROM accounts")]
    years = sorted({int(r[0]) for r in conn.execute(
        "SELECT substr(statement_period,1,4) FROM imported_statements") if str(r[0]).isdigit()})
    orig = database.get_conn
    database.get_conn = _ro_conn
    try:
        out: dict[int, set[tuple[str, int]]] = {}
        for fy in years:
            for ent in entities:
                cov = compute_period_coverage(ent, fy)
                for acct, months in cov.missing.items():
                    for m in months:
                        out.setdefault(fy, set()).add((types.get(acct, "?"), m))
        return out
    finally:
        database.get_conn = orig


def _import_preview_lines(path: str) -> list[str]:
    folder = Path(path).expanduser()
    if not folder.is_dir():
        return ["import-preview: statements folder not found"]
    try:
        with _silenced():
            from ledger_agent.core.database import _resolve_db_path

            real_db = _resolve_db_path(None).resolve()
        if not real_db.is_file():
            return ["import-preview: real database not found"]
        found: dict = {}

        def _inspect(tmp_db, report):

            conn = _ro_connect(tmp_db)
            try:
                found["temp"] = _statement_set(conn)
            finally:
                conn.close()
            found["report"] = (int(report.imported), int(report.skipped), int(report.failed))
            names = Counter(report.failed_files)
            reasons: Counter = Counter()
            for pdf in sorted(folder.rglob("*.pdf")):
                if names.get(pdf.name, 0) > 0:
                    names[pdf.name] -= 1
                    reasons[_failure_reason(pdf)] += 1
            found["reasons"] = reasons

        with _silenced():
            _load_script("owner_draw_reimport_check").run(folder, out=io.StringIO(),
                                                          inspect=_inspect)
            conn = _ro_connect(real_db)
            try:
                real = _statement_set(conn)
                missing = _real_missing(conn)
            finally:
                conn.close()
        if "temp" not in found:
            return ["import-preview: unavailable (import did not run)"]
    except Exception as exc:  # noqa: BLE001
        return [f"import-preview: unavailable ({type(exc).__name__})"]
    parsed, skipped, failed = found["report"]
    new = sorted(found["temp"] - real)
    out = [f"import-preview: parsed={parsed} skipped={skipped} failed={failed}",
           f"import-preview: new statements={len(new)}"]
    for t, p, r in new:
        out.append(f"import-preview: new account_type={_safe(_SAFE_TYPE, t)} "
                   f"period={_safe(_SAFE_PERIOD, p)} parser={_safe(_SAFE_PARSER, r)}")
    for word in _PREVIEW_REASONS:
        if found["reasons"].get(word):
            out.append(f"import-preview: failed by reason: {word}={int(found['reasons'][word])}")
    new_keys = set()
    for t, p, _r in new:
        if _SAFE_PERIOD.fullmatch(p):
            new_keys.add((t, int(p[:4]), int(p[5:7])))
    for fy in sorted(missing):
        filled = sum(1 for t, m in missing[fy] if (t, fy, m) in new_keys)
        out.append(f"import-preview: FY{int(fy)} missing months filled={filled}/{len(missing[fy])}")
    kept, _dropped = _allow(out, _PREVIEW_LINE)
    return kept


def _warm_locator_lines(db_path: Path | None = None, pdf_roots: tuple = ()) -> list[str]:
    """X-21: fill the persistent statement-locator cache (the one sanctioned writer)."""
    try:
        with _silenced():
            import ledger_agent.core.parsers  # noqa: F401  (registers parsers)
            from ledger_agent.core import statement_locator as sl
            from ledger_agent.core.database import _resolve_db_path
            from ledger_agent.core.parsers.registry import ParserRegistry

            conn = _ro_connect(Path(db_path) if db_path else _resolve_db_path(None))
            try:
                rows = conn.execute(
                    "SELECT i.parser_id, i.statement_period, i.source_file,"
                    " a.account_number_masked FROM imported_statements i"
                    " LEFT JOIN accounts a ON a.id = i.account_id").fetchall()
            finally:
                conn.close()
            sl.clear_cache()
            roots_by: dict = {}
            n_rows = located = 0
            for pid, period, src, masked in rows:
                cls = ParserRegistry.get(pid)
                if cls is None:
                    continue
                n_rows += 1
                roots = sl.roots_for(src, pdf_roots)
                roots_by.setdefault(pid, []).extend(r for r in roots if r not in roots_by[pid])
                if sl.find_statement(cls, period, masked or "", src, pdf_roots) is not None:
                    located += 1
            total = complete = 0
            for pid, roots in roots_by.items():
                cls = ParserRegistry.get(pid)
                for pdf in sl.candidates(cls, roots):
                    total += 1
                    complete += sl._meta(cls, pdf) is not None
            sl.flush()
            entries = len(sl._load())
    except Exception as exc:  # noqa: BLE001
        return [f"locator cache: unavailable ({type(exc).__name__})"]
    return [f"locator cache: parsers={len(roots_by)} rows={n_rows} located={located} "
            f"entries={entries} meta_complete={complete}"]


def _owner_modes(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="goal_check.py", add_help=False)
    ap.add_argument("--tieout", type=int, action="append", default=[])
    ap.add_argument("--tieout-diag", type=int, action="append", default=[])
    ap.add_argument("--pdf-root", action="append", default=[])
    ap.add_argument("--reclassify", type=int, action="append", default=[])
    ap.add_argument("--include-unversioned", action="store_true")
    ap.add_argument("--owner-draws", default=None)
    ap.add_argument("--import-preview", default=None)
    ap.add_argument("--reimport-preview", default=None)
    ap.add_argument("--warm-locator-cache", action="store_true")
    ap.add_argument("--cash-coded", action="store_true")
    ap.add_argument("--diag", nargs=2, action="append", default=[], metavar=("NAME", "YEAR"))
    args = ap.parse_args(argv)
    if not _force_local_ai():
        print("refused: could not force the local AI backend")
        return 2
    for fy in args.tieout:
        for line in _tieout_lines(fy):
            print(line)
    for fy in args.tieout_diag:
        for line in _tieout_diag_lines(fy, pdf_roots=tuple(Path(r) for r in args.pdf_root)):
            print(line)
    for fy in args.reclassify:
        for line in _reclassify_lines(fy, args.include_unversioned):
            print(line)
    if args.cash_coded:
        for line in _cash_coded_lines():
            print(line)
    if args.owner_draws is not None:
        for line in _owner_draw_lines(args.owner_draws):
            print(line)
    if args.import_preview is not None:
        for line in _import_preview_lines(args.import_preview):
            print(line)
    if args.reimport_preview is not None:
        for line in _reimport_preview_lines(args.reimport_preview):
            print(line)
    if args.warm_locator_cache:
        for line in _warm_locator_lines(pdf_roots=tuple(Path(r) for r in args.pdf_root)):
            print(line)
    for name, year in args.diag:
        if not year.isdigit():
            print("diag: YEAR must be a number")
            continue
        for line in _named_diag_lines(name, int(year),
                                      pdf_roots=tuple(Path(r) for r in args.pdf_root)):
            print(line)
    return 0


_NEW_FLAGS = ("--tieout", "--tieout-diag", "--reclassify", "--owner-draws",
              "--import-preview", "--reimport-preview", "--warm-locator-cache", "--diag",
              "--cash-coded")


def main(argv: list[str]) -> int:
    _load_dotenv()
    if any(a in _NEW_FLAGS for a in argv):
        return _owner_modes(argv)
    if argv[:1] == ["--transfers"]:
        with _silenced():
            from ledger_agent.core import api
        for fy in [int(a) for a in argv[1:]] or [dt.date.today().year - 1]:
            for line in _transfer_triage(api, fy):
                print(line)
        return 0
    years = [int(a) for a in argv] or [dt.date.today().year - 1, dt.date.today().year]
    with _silenced():
        from ledger_agent.core import api, privacy
        from ledger_agent.core import config as cfg

    for fy in years:
        for line in _audit_lines(api, fy):
            print(line)
        print(_lines_tie(api, fy))
        print(_balance_line(api, fy))
        print(_tax_line(api, fy))
        for line in _gap_lines(api, fy):
            print(line)
        print(_coding_line(fy))
    with _silenced():
        unavailable = privacy.protected_names_unavailable()
        kinds = [kind for kind, _name in privacy.get_protected_names()]
    print("goal7 names configured: "
          f"entity={kinds.count('entity') >= 1} "
          f"partner_1={kinds.count('person') >= 1} "
          f"partner_2={kinds.count('person') >= 2}")
    print(f"goal7 protected-name list unreadable (fails closed): {unavailable}")
    print(f"goal7 egress mode: {cfg.AI_EGRESS_MODE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
