from __future__ import annotations

import calendar
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from ledger_agent.core.config import NOT_TAX_ADVICE_DISCLAIMER

log = logging.getLogger(__name__)

# ── Module-level partner table (ARCH-19 / CRIT-03) ───────────────────────────
# Keys are the canonical partner_id strings used by CLI/MCP/bridge.
# Each value is (name, capital_pct, profit_loss_pct).
# Capital and P&L splits are independent in partnership accounting (K-1 Part II J).
# Default split for the reference ENTITY_A: partner_1 majority capital / full P&L,
# partner_2 minority capital / no P&L share.  Override via env vars without
# touching code.
def _build_partners() -> dict[str, tuple[str, Decimal, Decimal]]:
    return {
        "partner_1": (
            os.environ.get("FI_PARTNER_1_NAME", "Partner A"),
            Decimal(os.environ.get("FI_PARTNER_1_CAPITAL", "0.99")),
            Decimal(os.environ.get("FI_PARTNER_1_PL", "1.00")),
        ),
        "partner_2": (
            os.environ.get("FI_PARTNER_2_NAME", "Partner B"),
            Decimal(os.environ.get("FI_PARTNER_2_CAPITAL", "0.01")),
            Decimal(os.environ.get("FI_PARTNER_2_PL", "0.00")),
        ),
    }


PARTNERS: dict[str, tuple[str, Decimal, Decimal]] = _build_partners()


# ── Dataclasses ───────────────────────────────────────────────────────────────

@dataclass
class ImportReport:
    imported: int = 0
    skipped: int = 0
    failed: int = 0
    failed_files: list[str] = field(default_factory=list)
    periods_added: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.failed == 0


INCOMPLETE_YEAR_MESSAGE = (
    "Fiscal year is not complete: statements missing for some months, or not matching the books; "
    "pass allow_partial=True for provisional figures"
)


class IncompleteYearError(ValueError):
    """Year-end output refused: some month x account has no statement (Q-05).

    The message is fixed text: no account ids, no values.
    """


@dataclass
class Form1065:
    fiscal_year: int = 0
    entity_name: str = ""
    ein_masked: str = ""
    total_income: Decimal = Decimal("0")
    total_deductions: Decimal = Decimal("0")
    ordinary_business_income: Decimal = Decimal("0")
    net_short_term_capital_gain: Decimal = Decimal("0")
    net_long_term_capital_gain: Decimal = Decimal("0")
    dividend_income: Decimal = Decimal("0")
    interest_income: Decimal = Decimal("0")
    partner_ids: list[str] = field(default_factory=list)
    cost_of_goods_sold: Decimal = Decimal("0")
    gross_profit: Decimal = Decimal("0")
    investment_interest_expense: Decimal = Decimal("0")  # Schedule K line 13b
    disclaimer: str = NOT_TAX_ADVICE_DISCLAIMER
    # Q-05: True when produced with allow_partial=True for a year that is not fully covered.
    provisional: bool = False
    # C-06: lines 9-20 of page 1; sum(deduction_lines.values()) == total_deductions exactly.
    deduction_lines: dict[str, Decimal] = field(default_factory=dict)
    # Line 20 detail by COA code (codes with no dedicated 1065 line).
    other_deductions_detail: dict[str, Decimal] = field(default_factory=dict)


@dataclass
class ScheduleK1:
    fiscal_year: int = 0
    partner_id: str = ""
    partner_name: str = ""
    capital_pct: Decimal = Decimal("0")
    profit_loss_pct: Decimal = Decimal("0")
    ordinary_income_loss: Decimal = Decimal("0")
    net_stcg: Decimal = Decimal("0")
    net_ltcg: Decimal = Decimal("0")
    dividend_income: Decimal = Decimal("0")
    interest_income: Decimal = Decimal("0")
    disclaimer: str = NOT_TAX_ADVICE_DISCLAIMER
    # R-05: net owner draws / distributions (coa 3040) for the year.  Transactions carry no
    # partner attribution, so the entity total is allocated by capital_pct (remainder cent to
    # the last partner) and labelled as such.  OWNER NOTE: actual per-partner cash paid is not
    # recorded; replace with attributed amounts if the data ever carries them.
    distributions: Decimal = Decimal("0")
    distributions_entity_total: Decimal = Decimal("0")
    distributions_basis: str = "allocated_by_capital_pct"
    provisional: bool = False  # Q-05: see Form1065.provisional

    @property
    def ownership_pct(self) -> Decimal:
        """Deprecated alias for profit_loss_pct — kept for backwards compat."""
        return self.profit_loss_pct


@dataclass
class PTEEstimate:
    fiscal_year: int = 0
    net_income: Decimal = Decimal("0")
    total_annual_tax: Decimal = Decimal("0")
    effective_rate: Decimal = Decimal("0")
    quarterly_payment: Decimal = Decimal("0")
    quarterly_payments: list = field(default_factory=list)
    paid_ytd: Decimal = Decimal("0")
    remaining_balance: Decimal = Decimal("0")
    notes: str = ""
    disclaimer: str = NOT_TAX_ADVICE_DISCLAIMER
    # Period basis (see accounting/period_coverage.py):
    #   full_year | quarter_to_date | partial_quarter | insufficient_data
    basis: str = "full_year"
    through_period: str | None = None      # last statement month included, e.g. "2026-06"
    months_covered: int = 12
    ytd_net_income: Decimal = Decimal("0")  # actual (not annualized) income through_period
    required_to_date: Decimal = Decimal("0")  # cumulative installments due through last full Q
    missing_statements: dict = field(default_factory=dict)  # account_id → [missing months]


@dataclass
class ReconcileReport:
    fiscal_year: int = 0
    matched: int = 0
    unmatched: int = 0
    total_transfers: Decimal = Decimal("0")
    issues: list[str] = field(default_factory=list)
    disclaimer: str = NOT_TAX_ADVICE_DISCLAIMER

    @property
    def clean(self) -> bool:
        return len(self.issues) == 0


# ── Internal helpers ──────────────────────────────────────────────────────────

def _entity_and_periods(fiscal_year: int):
    from ledger_agent.core.database import EntityRepo, get_conn, init_db
    init_db()
    entities = EntityRepo.list_all()
    if not entities:
        raise ValueError("No entities found in database — run import_statements() first.")

    prefix = str(fiscal_year) + "-%"
    with get_conn() as conn:
        # Pick the entity that actually has data for this fiscal year.
        # If multiple entities do, prefer the one with the highest txn count.
        row = conn.execute(
            "SELECT a.entity_id, COUNT(*) AS n "
            "FROM transactions t "
            "JOIN accounts a ON a.id = t.account_id "
            "WHERE t.statement_period LIKE ? "
            "GROUP BY a.entity_id "
            "ORDER BY n DESC, a.entity_id ASC "
            "LIMIT 1",
            (prefix,),
        ).fetchone()

        if row:
            target_entity_id = row[0]
            entity = next((e for e in entities if e.id == target_entity_id), entities[0])
        else:
            entity = entities[0]

        rows = conn.execute(
            "SELECT DISTINCT t.statement_period "
            "FROM transactions t "
            "JOIN accounts a ON a.id = t.account_id "
            "WHERE a.entity_id = ? AND t.statement_period LIKE ? "
            "ORDER BY t.statement_period",
            (entity.id, prefix),
        ).fetchall()

    periods = [r[0] for r in rows if r[0]]
    return entity, periods


def _transactions_for_year(fiscal_year: int):
    """Return transactions for fiscal_year scoped to the active entity (ARCH-30)."""
    from ledger_agent.core.database import AccountRepo, TransactionRepo, get_conn, init_db
    init_db()
    entity, _ = _entity_and_periods(fiscal_year)
    accounts = AccountRepo.list_for_entity(entity.id)
    account_ids = {a.id for a in accounts}

    prefix = str(fiscal_year) + "-%"
    with get_conn() as conn:
        period_rows = conn.execute(
            "SELECT DISTINCT statement_period FROM transactions WHERE statement_period LIKE ?",
            (prefix,),
        ).fetchall()
    periods = [r[0] for r in period_rows if r[0]]
    if not periods or not account_ids:
        return []
    return TransactionRepo.list_for_periods(periods, account_ids=list(account_ids))


# ── Public API ────────────────────────────────────────────────────────────────

def import_statements(
    folder: Path,
    *,
    allow_partial: bool = False,
) -> ImportReport:
    """Import statement PDFs.

    ``allow_partial`` is reserved and currently a no-op: imports never refuse.  The
    completeness gate (Q-05) lives on the year-end outputs (``generate_form_1065`` /
    ``generate_k1``), not on import.
    """
    import ledger_agent.core.parsers  # noqa: F401 — trigger auto-discovery
    from ledger_agent.core.database import (
        AccountRepo,
        EntityRepo,
        ImportRegistry,
        PositionRepo,
        SnapshotRepo,
        TransactionRepo,
        init_db,
    )
    from ledger_agent.core.parsers.base import BaseStatementParser
    from ledger_agent.core.parsers.registry import ParserRegistry

    folder = Path(folder).expanduser().resolve()
    if not folder.is_dir():
        raise ValueError(f"Folder does not exist: {folder}")

    init_db()
    report = ImportReport()

    # Ensure default entity exists before processing any file
    entities = EntityRepo.list_all()
    if entities:
        entity = entities[0]
    else:
        from ledger_agent.core.models import Entity
        _default_name = os.environ.get("FI_DEFAULT_ENTITY_NAME", "Entity")
        entity = Entity(name=_default_name, entity_type="LLC", state="MO")
        EntityRepo.upsert(entity)

    pdf_files = sorted(folder.rglob("*.pdf"))
    # C-03: entities whose accounts received rows in this run (transfer-candidate pass).
    touched_entities: set[str] = set()
    touched_years: dict[str, set[int]] = {}
    for pdf_path in pdf_files:
        try:
            raw_text = BaseStatementParser.extract_text(pdf_path)
            parser_cls = ParserRegistry.detect(raw_text)
            if parser_cls is None:
                log.warning("No parser matched: %s", pdf_path.name)
                report.failed += 1
                report.failed_files.append(pdf_path.name)
                continue

            stmt = parser_cls().parse(pdf_path)

            # Get or create account
            from ledger_agent.core.models import Account, AccountType, StatementType
            _stmt_to_acct_type = {
                StatementType.BANK_CHECKING: AccountType.CHECKING,
                StatementType.BANK_SAVINGS: AccountType.SAVINGS,
                StatementType.BROKERAGE: AccountType.BROKERAGE,
                StatementType.CREDIT_CARD: AccountType.CREDIT_CARD,
            }
            inferred_type = _stmt_to_acct_type.get(stmt.statement_type, AccountType.CHECKING)
            acct = AccountRepo.find(stmt.institution, stmt.account_number_masked or "****")
            if acct is None:
                acct = Account(
                    entity_id=entity.id,
                    name=stmt.institution,
                    institution=stmt.institution,
                    account_type=inferred_type,
                    account_number_masked=stmt.account_number_masked or "****",
                )
                AccountRepo.upsert(acct)
            elif acct.account_type == AccountType.CHECKING and inferred_type != AccountType.CHECKING:
                acct.account_type = inferred_type
                AccountRepo.upsert(acct)

            # Idempotency: skip if (account, period) already imported
            if ImportRegistry.already_imported(acct.id, stmt.statement_period):
                SnapshotRepo.refresh_period_start(acct.id, stmt.snapshot)
                report.skipped += 1
                continue

            if stmt.transactions:
                for t in stmt.transactions:
                    t.account_id = acct.id
                TransactionRepo.bulk_insert(stmt.transactions)
                if acct.entity_id:
                    touched_entities.add(acct.entity_id)
                    _yr = str(stmt.statement_period or "")[:4]
                    if _yr.isdigit():
                        touched_years.setdefault(acct.entity_id, set()).add(int(_yr))

                # V9 fix: classify unclassified transactions and persist the
                # coa_code back to the DB immediately.  classify_batch() calls
                # TransactionRepo.update_coa() for every txn it assigns, so the
                # DB and the in-memory objects stay in sync.  Without this call
                # the MCP import path left coa_code='' in the DB; reports then
                # silently skipped those rows, producing non-deterministic totals
                # across re-runs whenever heuristics changed.
                to_classify = [t for t in stmt.transactions if not t.coa_code]
                if to_classify:
                    try:
                        from ledger_agent.core.intelligence.classifier import classify_batch
                        classify_batch(to_classify)  # non-interactive: unmatched → 9999
                        log.info(
                            "Classified %d transactions from %s",
                            len(to_classify), pdf_path.name,
                        )
                    except Exception as cls_exc:
                        # Classification is best-effort; don't fail the import.
                        log.warning(
                            "Classification skipped for %s: %s",
                            pdf_path.name, cls_exc,
                        )

                # ARCH-29: Reclassify partner tax payments to equity draws (3040)
                try:
                    stmt_year = None
                    if stmt.statement_period:
                        try:
                            stmt_year = int(stmt.statement_period.split("-")[0])
                        except (ValueError, IndexError) as period_parse_exc:
                            log.debug(
                                "Could not parse statement_period '%s' for %s; "
                                "falling back to transaction dates: %s",
                                stmt.statement_period,
                                pdf_path.name,
                                period_parse_exc,
                            )
                    if stmt_year is None and stmt.transactions:
                        for t in stmt.transactions:
                            if t.date:
                                stmt_year = t.date.year
                                break
                    if stmt_year:
                        from ledger_agent.core.accounting.withholding import (
                            reclassify_partner_withholding,
                        )
                        n_reclassified = reclassify_partner_withholding(entity.id, stmt_year)
                        if n_reclassified:
                            log.info(
                                "Reclassified %d partner withholding txn(s) for FY%d (%s)",
                                n_reclassified, stmt_year, pdf_path.name,
                            )
                except Exception as rw_exc:
                    log.warning(
                        "Withholding reclassification skipped for %s: %s",
                        pdf_path.name, rw_exc,
                    )

            if stmt.positions:
                for p in stmt.positions:
                    p.account_id = acct.id
                PositionRepo.upsert_period(stmt.positions)

            if stmt.snapshot:
                stmt.snapshot.account_id = acct.id
                SnapshotRepo.upsert(stmt.snapshot)

            ImportRegistry.record(str(pdf_path), stmt.parser_id, acct.id, stmt.statement_period)

            if stmt.statement_period and stmt.statement_period not in report.periods_added:
                report.periods_added.append(stmt.statement_period)
            report.imported += 1
            log.info("Imported %s (%s, %d txns)", pdf_path.name, stmt.statement_period,
                     len(stmt.transactions))

        except Exception as exc:
            log.error("Failed to import %s: %s", pdf_path.name, exc)
            report.failed += 1
            report.failed_files.append(pdf_path.name)

    # C-03 / Q-03 / R-10: every post-import step lives in post_import().
    post_import(sorted(touched_entities), touched_years)

    return report


def post_import(
    entity_ids,
    fiscal_years: dict[str, set[int]] | None = None,
) -> dict[str, dict[str, int]]:
    """R-10: the single post-import hook, shared by every import path.

    Per entity, in order: confirm transfer candidates (C-03) -> link PTET payments
    (Q-03) -> persist reconciliation (``is_reconciled``) for each affected fiscal
    year, scoped to that entity.  Each step is isolated: a failure logs a WARNING with
    the exception type name only and the next step still runs.  ``fiscal_years`` maps
    entity id to years; when an entity has none, its years are read from its
    transactions.  Import path only.  Returns per-entity counts for the caller to show.
    """
    out: dict[str, dict[str, int]] = {}
    years_map = fiscal_years or {}
    for entity_id in sorted(set(entity_ids)):
        res = {"confirmed": 0, "linked": 0, "reconciled": 0, "unmatched": 0}
        out[entity_id] = res
        try:
            res["confirmed"] = confirm_transfer_candidates(entity_id)
            if res["confirmed"]:
                log.info("Confirmed %d internal transfer leg(s) by opposite-leg match",
                         res["confirmed"])
        except Exception as xfer_exc:
            log.warning("Transfer-candidate confirmation skipped: %s",
                        type(xfer_exc).__name__)
        try:
            res["linked"] = link_statement_pte_payments(entity_id)
        except Exception as pte_exc:
            log.warning("PTET payment linking skipped: %s", type(pte_exc).__name__)
        try:
            years = set(years_map.get(entity_id) or ())
            if not years:
                years = _entity_fiscal_years(entity_id)
            for year in sorted(years):
                rep = reconcile_year(year, persist=True, entity_id=entity_id)
                res["reconciled"] += rep.matched
                res["unmatched"] += rep.unmatched
        except Exception as rec_exc:
            log.warning("Reconciliation persist skipped: %s", type(rec_exc).__name__)
    return out


def _entity_fiscal_years(entity_id: str) -> set[int]:
    from ledger_agent.core.database import get_conn, init_db
    init_db()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT substr(t.statement_period, 1, 4) FROM transactions t "
            "JOIN accounts a ON a.id = t.account_id WHERE a.entity_id = ?",
            (entity_id,),
        ).fetchall()
    return {int(r[0]) for r in rows if r[0] and str(r[0]).isdigit()}


def _pte_quarter_for(paid: date) -> tuple[int, str]:
    """Map a payment date to (fiscal_year, quarter) using the pte_estimate due dates."""
    from ledger_agent.core.accounting.tax_estimator import get_quarterly_due_date

    if paid <= get_quarterly_due_date("Q4", paid.year - 1):
        return paid.year - 1, "Q4"
    for q in ("Q1", "Q2", "Q3"):
        if paid <= get_quarterly_due_date(q, paid.year):
            return paid.year, q
    return paid.year, "Q4"


def link_statement_pte_payments(entity_id: str) -> int:
    """Q-03: create one ``pte_payments`` row per entity-level PTET statement row.

    Only rows coded 5045 and tagged ``ptet_payment`` count (partner estimates are
    draws; ambiguous 9999 rows never qualify).  Idempotent: ``source`` is
    ``statement:<txn_id>``.  A manual entry for the same entity + fiscal year +
    quarter wins; the statement row is skipped with a value-free warning.
    Returns the number of rows created.  Import path only.
    """
    import uuid as _uuid

    from ledger_agent.core.accounting.withholding import PTET_CODE, PTET_TAG
    from ledger_agent.core.database import AccountRepo, get_conn, init_db

    init_db()
    account_ids = [a.id for a in AccountRepo.list_for_entity(entity_id)]
    if not account_ids:
        return 0
    ph = ",".join("?" for _ in account_ids)
    created = 0
    skipped_manual: dict[str, int] = {}
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, date, amount FROM transactions WHERE account_id IN ({ph})"
            " AND coa_code=? AND tags LIKE ? ORDER BY date, id",
            [*account_ids, PTET_CODE, f'%"{PTET_TAG}"%'],
        ).fetchall()
        for r in rows:
            amt = Decimal(str(r["amount"]))
            if amt >= 0:
                continue  # refunds / inflows are not payments
            src = f"statement:{r['id']}"
            if conn.execute(
                "SELECT 1 FROM pte_payments WHERE source=?", (src,)
            ).fetchone():
                continue
            paid = date.fromisoformat(str(r["date"])[:10])
            fy, q = _pte_quarter_for(paid)
            manual = conn.execute(
                "SELECT 1 FROM pte_payments WHERE entity_id=? AND fiscal_year=? AND quarter=?"
                " AND source NOT LIKE 'statement:%'",
                (entity_id, fy, q),
            ).fetchone()
            if manual:
                key = f"FY{fy} {q}"
                skipped_manual[key] = skipped_manual.get(key, 0) + 1
                continue
            conn.execute(
                "INSERT INTO pte_payments"
                "(id,entity_id,fiscal_year,quarter,paid_on,amount,source,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    str(_uuid.uuid4()), entity_id, fy, q, str(r["date"])[:10],
                    str((-amt).quantize(Decimal("0.01"))), src,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            created += 1
    for key, n in skipped_manual.items():
        log.warning(
            "PTET statement payment skipped (%s): manual entry exists; %d row(s)", key, n
        )
    return created


def confirm_transfer_candidates(entity_id: str) -> int:
    """C-12: public import-time entry point for the C-03 transfer-candidate pass.

    For import paths that insert and classify on their own (the CLI ``cmd_import`` and
    quick scan).  Call it once per affected entity after classification and before
    any post-import reconcile.  Entity-scoped and idempotent; returns the number of
    rows promoted to 9000.  Never call it from read / report paths.
    """
    return _confirm_transfer_candidates(entity_id)


def _confirm_transfer_candidates(entity_id: str) -> int:
    """Candidate promotion (C-03), then same-entity opposite-leg pairing (C-25).

    Returns the number of rows newly flagged as internal transfers.
    """
    from ledger_agent.core.database import AccountRepo

    account_ids = [a.id for a in AccountRepo.list_for_entity(entity_id)]
    _apply_owner_accounts(account_ids)
    _reopen_settled_legs(account_ids)
    promoted = _promote_transfer_candidates(account_ids)
    paired = _pair_opposite_legs(account_ids)
    _settle_unpaired_legs(account_ids)
    _type_transfer_legs(account_ids)
    return promoted + paired


def _type_transfer_legs(account_ids: list[str]) -> None:
    """C-32: a row flagged as a transfer is typed transfer_out / transfer_in by its sign.

    The reconciler pairs by type, so a card payment that a bank prints as a plain debit
    would otherwise never meet its other side.  Idempotent.
    """
    from ledger_agent.core.database import get_conn

    if not account_ids:
        return
    marks = ",".join("?" for _ in account_ids)
    with get_conn() as conn:
        conn.execute(
            "UPDATE transactions SET transaction_type = CASE WHEN CAST(amount AS REAL) < 0"
            " THEN 'transfer_out' ELSE 'transfer_in' END"
            f" WHERE account_id IN ({marks}) AND is_transfer = 1"
            " AND transaction_type IN ('debit', 'credit') AND CAST(amount AS REAL) != 0",
            list(account_ids),
        )


def _apply_owner_accounts(account_ids: list[str]) -> int:
    """C-30: recode stored transfers to / from a listed owner account (D2 / D15).

    Parsers pre-code brokerage transfers as 9000, and the classifier skips pre-coded rows,
    so the owner rule is applied here for every import path.  Only rows still coded as
    transfers are touched.  Idempotent.  Returns the rows recoded.
    """
    from ledger_agent.core.audit import audit
    from ledger_agent.core.database import TransactionRepo
    from ledger_agent.core.intelligence.classifier import (
        CLASSIFIER_VERSION,
        TRANSFER_CANDIDATE_TAG,
        _persist_owner_draw_fields,
    )
    from ledger_agent.core.intelligence.owner_draws import apply_owner_draw_rule

    recoded = 0
    for t in TransactionRepo.list_transfer_legs(account_ids, TRANSFER_CANDIDATE_TAG):
        prior = t.coa_code
        if not t.is_transfer or prior != "9000":
            continue
        if apply_owner_draw_rule(t) not in ("draw", "contribution"):
            continue
        TransactionRepo.update_coa_with_meta(
            t.id, t.coa_code, t.coa_name, CLASSIFIER_VERSION, 1.0, is_transfer=False)
        _persist_owner_draw_fields(t)
        audit("classifier.reassigned", transaction_id=t.id, prior_coa_code=prior,
              coa_code=t.coa_code, classifier_version=CLASSIFIER_VERSION,
              source="c30_owner_account")
        recoded += 1
    return recoded


def _reopen_settled_legs(account_ids: list[str]) -> int:
    """C-31: a settled row whose other side has arrived becomes a transfer again.

    Statements are imported one account and one month at a time, so the opposite leg may
    come later.  Only rows still carrying the code their ``settled:`` rule gave are
    touched (a person's recode stands).  The partner must be an unpaired transfer leg, a
    transfer candidate, an unclassified row or another settled row.  Returns the count.
    """
    from dataclasses import replace

    from ledger_agent.core.audit import audit
    from ledger_agent.core.database import TransactionRepo, get_conn
    from ledger_agent.core.intelligence.classifier import (
        CLASSIFIER_VERSION,
        TRANSFER_CANDIDATE_TAG,
    )
    from ledger_agent.core.intelligence.reconciler import reconcile
    from ledger_agent.core.intelligence.settlement import (
        SETTLED_TAG_PREFIX,
        settle_unpaired_leg,
        settled_rule,
    )
    from ledger_agent.core.models import TransactionType

    if not account_ids:
        return 0
    marks = ",".join("?" for _ in account_ids)
    with get_conn() as conn:
        rows = [TransactionRepo._row_to_model(r) for r in conn.execute(
            f"SELECT * FROM transactions WHERE account_id IN ({marks})"
            " AND (is_transfer=1 OR coa_code IN ('', '9999') OR tags LIKE ? OR tags LIKE ?)"
            " ORDER BY date, id",
            [*account_ids, f'%"{SETTLED_TAG_PREFIX}%', f'%"{TRANSFER_CANDIDATE_TAG}"%'],
        ).fetchall()]

    def _still_settled(t) -> bool:
        rule = settled_rule(t.tags)
        result = settle_unpaired_leg(t) if rule and not t.is_transfer else None
        return result is not None and (result.rule, result.code) == (rule, t.coa_code)

    settled = {t.id for t in rows if _still_settled(t)}
    if not settled:
        return 0

    def _leg(t):
        return replace(t, transaction_type=(TransactionType.TRANSFER_OUT if t.amount < 0
                                            else TransactionType.TRANSFER_IN))

    flagged = [_leg(t) for t in rows if t.is_transfer]
    _, unpaired = reconcile(flagged)  # a leg that has its partner never takes another
    others = [
        _leg(t) for t in rows if not t.is_transfer and t.amount and (
            t.id in settled or t.coa_code in ("", "9999")
            or TRANSFER_CANDIDATE_TAG in (t.tags or []))
        and t.coa_code not in ("3010", "3040")
    ]
    matches, _ = reconcile(unpaired + others)
    reopened = 0
    for m in matches:
        for leg in (m.outgoing, m.incoming):
            if leg.id not in settled:
                continue
            TransactionRepo.update_coa_with_meta(
                leg.id, "9000", "Inter-Account Transfer", CLASSIFIER_VERSION, 1.0,
                is_transfer=True)
            TransactionRepo.set_tags(
                leg.id, [t for t in leg.tags if not t.startswith(SETTLED_TAG_PREFIX)])
            with get_conn() as conn:
                conn.execute("UPDATE transactions SET transaction_type=? WHERE id=?",
                             (leg.transaction_type.value, leg.id))
            audit("classifier.reassigned", transaction_id=leg.id,
                  prior_coa_code=leg.coa_code, coa_code="9000",
                  classifier_version=CLASSIFIER_VERSION, source="c31_reopen")
            reopened += 1
    return reopened


def _settle_unpaired_legs(account_ids: list[str]) -> int:
    """C-30: recode internal-transfer legs that have no opposite leg in any account.

    Runs after both pairing passes.  Legs that reverse each other inside one account are
    left alone, and so is a row that names one of the entity's own accounts (its statement
    may be missing).  ``settlement.settle_unpaired_leg`` decides; no rule, no change.
    Idempotent: a settled row is no longer a transfer.  Returns the rows recoded.
    """
    import re
    from dataclasses import replace

    from ledger_agent.core.accounting.self_audit import same_account_reversals
    from ledger_agent.core.audit import audit
    from ledger_agent.core.database import TransactionRepo, get_conn
    from ledger_agent.core.intelligence.classifier import (
        CLASSIFIER_VERSION,
        TRANSFER_CANDIDATE_TAG,
    )
    from ledger_agent.core.intelligence.owner_draws import account_refs, known_account_last4
    from ledger_agent.core.intelligence.reconciler import reconcile
    from ledger_agent.core.intelligence.settlement import (
        SETTLED_TAG_PREFIX,
        settle_unpaired_leg,
        settled_rule,
    )
    from ledger_agent.core.models import TransactionType

    legs = [
        replace(t, transaction_type=(TransactionType.TRANSFER_OUT if t.amount < 0
                                     else TransactionType.TRANSFER_IN))
        for t in TransactionRepo.list_transfer_legs(account_ids, TRANSFER_CANDIDATE_TAG)
        if t.is_transfer
    ]
    if not any(settle_unpaired_leg(t) for t in legs):
        return 0
    _, unpaired = reconcile(legs)
    reversed_ids = {t.id for pair in same_account_reversals(unpaired) for t in pair}
    settled = 0
    for leg in unpaired:
        result = None if leg.id in reversed_ids else settle_unpaired_leg(leg)
        if result is None:
            continue
        # C-31: keep a specific code, and a row a person put back after it was settled.
        if leg.coa_code not in ("", "9000", "9999") or settled_rule(leg.tags):
            continue
        text = f"{leg.description} {leg.raw_description}"
        refs = {*account_refs(text), *re.findall(r"(?<!\d)\d{4}(?!\d)", text)}
        if refs & known_account_last4(leg.account_id):
            continue
        prior = leg.coa_code
        TransactionRepo.update_coa_with_meta(
            leg.id, result.code, result.name, CLASSIFIER_VERSION, 0.8, is_transfer=False)
        TransactionRepo.set_tags(
            leg.id, [*(leg.tags or []), SETTLED_TAG_PREFIX + result.rule])
        kind = TransactionType.DEBIT if leg.amount < 0 else TransactionType.CREDIT
        with get_conn() as conn:
            conn.execute("UPDATE transactions SET transaction_type=? WHERE id=?",
                         (kind.value, leg.id))
        audit("classifier.reassigned", transaction_id=leg.id, prior_coa_code=prior,
              coa_code=result.code, classifier_version=CLASSIFIER_VERSION, source="c30_settle")
        settled += 1
    return settled


def _promote_transfer_candidates(account_ids: list[str]) -> int:
    """C-03: promote ``transfer_candidate`` rows that have an opposite leg.

    Parsers emit generic ZELLE / WIRE / TRANSFER rows without an own-account cue as
    candidates (``is_transfer=False``), and the classifier codes them like any other
    row.  Here, entity-scoped (ARCH-30), the reconciler looks for the opposite leg:

    1. Existing internal transfers (``is_transfer=1``) are paired among themselves
       first, so a candidate never takes a leg that already has its partner.
    2. Candidates are then paired with each other and with the still-unpaired
       transfers: same absolute amount, different account of this entity, within
       ``MATCH_WINDOW_DAYS``.

    Each matched candidate becomes 9000 / ``is_transfer=True`` (and loses any
    ``owner_draw_candidate`` tag: it stayed inside the entity).  Unmatched candidates
    keep the classifier's result.  Rows coded 3040 (owner draw / distribution) and
    contributions from a listed owner account are never promoted.  Idempotent: a promoted row is an internal transfer on the next
    run and is paired in step 1.  Returns the number of rows promoted.
    """
    from dataclasses import replace

    from ledger_agent.core.database import TransactionRepo
    from ledger_agent.core.intelligence.classifier import (
        CLASSIFIER_VERSION,
        TRANSFER_CANDIDATE_TAG,
    )
    from ledger_agent.core.intelligence.owner_draws import (
        OWNER_DRAW_CANDIDATE_TAG,
        is_listed_owner_contribution,
    )
    from ledger_agent.core.intelligence.reconciler import reconcile
    from ledger_agent.core.models import TransactionType

    rows = TransactionRepo.list_transfer_legs(account_ids, TRANSFER_CANDIDATE_TAG)
    if not rows:
        return 0

    def _as_leg(t):
        # The reconciler pairs by type; type each leg by its sign (some stored
        # 9000 rows are typed debit/credit).  Copies only: rows are not mutated.
        kind = TransactionType.TRANSFER_OUT if t.amount < 0 else TransactionType.TRANSFER_IN
        return replace(t, transaction_type=kind)

    transfers = [_as_leg(t) for t in rows if t.is_transfer]
    candidates = [
        _as_leg(t) for t in rows
        if not t.is_transfer and t.coa_code != "3040"
        and not is_listed_owner_contribution(t)
        and TRANSFER_CANDIDATE_TAG in (t.tags or [])
    ]
    if not candidates:
        return 0

    paired, _ = reconcile(transfers)
    taken = {t.id for m in paired for t in (m.outgoing, m.incoming)}
    pool = candidates + [t for t in transfers if t.id not in taken]
    matches, _ = reconcile(pool)

    candidate_ids = {t.id for t in candidates}
    promoted = 0
    for m in matches:
        for leg in (m.outgoing, m.incoming):
            if leg.id not in candidate_ids:
                continue
            TransactionRepo.update_coa_with_meta(
                leg.id, "9000", "Inter-Account Transfer",
                CLASSIFIER_VERSION, 1.0, is_transfer=True,
            )
            if OWNER_DRAW_CANDIDATE_TAG in (leg.tags or []):
                TransactionRepo.set_tags(
                    leg.id, [tag for tag in leg.tags if tag != OWNER_DRAW_CANDIDATE_TAG]
                )
            promoted += 1
    return promoted


def _pair_opposite_legs(account_ids: list[str]) -> int:
    """C-25: flag the unflagged opposite leg of a still-unpaired internal transfer.

    Example: a card payment flagged on the card account whose checking outflow is
    not.  The other leg must be in another account of the same entity (the caller
    passes one entity's accounts), carry the opposite amount and sit within
    ``MATCH_WINDOW_DAYS``; the match must be unique in both directions.

    Never demotes a code: an unclassified or 9000 row becomes 9000; a row coded to
    an asset / liability account keeps its code and only gets the flag; a row with
    any other code is left untouched (flagging it would drop it from the P&L).
    Both legs of a new pair are retyped transfer_out / transfer_in, the only types
    ``reconcile`` pairs.  Idempotent.  Returns the rows newly flagged.
    """
    from dataclasses import replace

    from ledger_agent.core.accounting.withholding import AMBIGUOUS_TAX_TAG, PTET_TAG
    from ledger_agent.core.database import TransactionRepo, get_conn
    from ledger_agent.core.intelligence.classifier import CLASSIFIER_VERSION
    from ledger_agent.core.intelligence.owner_draws import OWNER_DRAW_CANDIDATE_TAG
    from ledger_agent.core.intelligence.reconciler import MATCH_WINDOW_DAYS, reconcile
    from ledger_agent.core.models import TransactionType

    if not account_ids:
        return 0
    ph = ",".join("?" for _ in account_ids)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM transactions WHERE account_id IN ({ph}) ORDER BY date, id",
            list(account_ids),
        ).fetchall()
    movement = (TransactionType.DEBIT, TransactionType.CREDIT,
                TransactionType.TRANSFER_IN, TransactionType.TRANSFER_OUT)
    txns = [
        t for t in (TransactionRepo._row_to_model(r) for r in rows)
        if t.transaction_type in movement and t.amount != 0
    ]

    def _kind(t):
        return TransactionType.TRANSFER_OUT if t.amount < 0 else TransactionType.TRANSFER_IN

    def _opposite(a, b) -> bool:
        return (a.account_id != b.account_id and a.amount == -b.amount
                and abs((a.date - b.date).days) <= MATCH_WINDOW_DAYS)

    def _retype(t) -> None:
        with get_conn() as conn:
            conn.execute("UPDATE transactions SET transaction_type=? WHERE id=?",
                         (_kind(t).value, t.id))

    flagged = [replace(t, transaction_type=_kind(t)) for t in txns if t.is_transfer]
    others = [
        t for t in txns
        if not t.is_transfer and not {PTET_TAG, AMBIGUOUS_TAX_TAG}.intersection(t.tags or [])
    ]
    if not any(_opposite(f, t) for f in flagged for t in others):
        return 0
    _, unpaired = reconcile(flagged)  # a leg that has its partner never takes another
    newly_flagged = 0
    for anchor in unpaired:
        found = [t for t in others if _opposite(anchor, t)]
        if len(found) != 1 or sum(_opposite(u, found[0]) for u in unpaired) != 1:
            continue  # none, or ambiguous: leave for a person
        leg = found[0]
        code = leg.coa_code or ""
        if code in ("", *_REVIEW_CODES):
            TransactionRepo.update_coa_with_meta(
                leg.id, "9000", "Inter-Account Transfer",
                CLASSIFIER_VERSION, 1.0, is_transfer=True,
            )
        elif code[:1] in ("1", "2"):
            with get_conn() as conn:
                conn.execute("UPDATE transactions SET is_transfer=1 WHERE id=?", (leg.id,))
        else:
            continue
        if OWNER_DRAW_CANDIDATE_TAG in (leg.tags or []):
            TransactionRepo.set_tags(
                leg.id, [tag for tag in leg.tags if tag != OWNER_DRAW_CANDIDATE_TAG]
            )
        _retype(anchor)
        _retype(leg)
        newly_flagged += 1
    return newly_flagged


def _accounts_opened_after(account_ids: list[str], period: str) -> set[str]:
    """C-32: accounts with nothing on record up to ``period`` and a first statement at zero.

    A first statement that opens with money (or does not state its opening balance) means
    earlier statements are missing, so that account stays a gap.
    """
    from ledger_agent.core.database import get_conn

    opened: set[str] = set()
    with get_conn() as conn:
        for account_id in account_ids:
            first_txn = conn.execute(
                "SELECT MIN(statement_period) FROM transactions WHERE account_id = ?",
                (account_id,)).fetchone()[0]
            first = conn.execute(
                "SELECT s.statement_period, s.beginning_balance, s.ending_balance,"
                " a.account_type FROM account_snapshots s JOIN accounts a"
                " ON a.id = s.account_id WHERE s.account_id = ?"
                " ORDER BY s.statement_period LIMIT 1",
                (account_id,)).fetchone()
            if first is None or first[0] <= period or (first_txn and first_txn <= period):
                continue
            opening = first["beginning_balance"]
            if opening is None and first["account_type"] == "credit_card":
                # Card statements are stored without an opening balance; derive it.
                moved = sum((Decimal(str(r[0])) for r in conn.execute(
                    "SELECT amount FROM transactions WHERE account_id = ?"
                    " AND statement_period = ?", (account_id, first[0]))), Decimal("0"))
                opening = abs(Decimal(str(first["ending_balance"] or 0))) - abs(moved)
            if opening is not None and Decimal(str(opening)) == 0:
                opened.add(account_id)
    return opened


def generate_balance_sheet(fiscal_year: int, period: str | None = None):
    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder
    from ledger_agent.core.database import get_conn, init_db
    from ledger_agent.core.exceptions import AggregationGap

    init_db()
    entity, periods = _entity_and_periods(fiscal_year)
    if not periods:
        raise ValueError(f"No statement data found for fiscal year {fiscal_year}.")

    last_period = period or _best_snapshot_period(fiscal_year) or periods[-1]
    if period is not None:
        if not period.startswith(f"{fiscal_year}-"):
            raise ValueError(f"period {period!r} is outside fiscal year {fiscal_year}.")
        # A month-end / quarter-end balance sheet only includes P&L earned up to that month.
        pl_periods = [p for p in periods if p <= period]
    else:
        pl_periods = periods
    bs = BalanceSheetBuilder(entity.id, last_period, pl_periods=pl_periods).build()
    skipped = bs.coverage.get("skipped_snapshots", [])

    # An "AggregationGap" is only a real gap if the account HAS other data in
    # the same fiscal year and is missing the terminal-period snapshot. If the
    # account has zero fiscal-year activity (snapshots + transactions), then
    # it simply wasn't open during that year — reclassify as a vacuous skip
    # rather than a hard error. Prevents opening a new account in FY2026 from
    # breaking the FY2024 / FY2025 balance sheet.
    year_prefix = f"{fiscal_year}-%"
    real_gaps: list[dict] = []
    acct_ids = list({s.get("account_id") for s in skipped if s.get("account_id")})
    snap_counts: dict[str, int] = {}
    txn_counts: dict[str, int] = {}
    if acct_ids:
        placeholders = ",".join("?" for _ in acct_ids)
        with get_conn() as conn:
            snap_rows = conn.execute(
                f"SELECT account_id, COUNT(*) FROM account_snapshots "
                f"WHERE account_id IN ({placeholders}) AND statement_period LIKE ? "
                f"GROUP BY account_id",
                (*acct_ids, year_prefix),
            ).fetchall()
            snap_counts = {r[0]: r[1] for r in snap_rows}

            txn_rows = conn.execute(
                f"SELECT account_id, COUNT(*) FROM transactions "
                f"WHERE account_id IN ({placeholders}) AND statement_period LIKE ? "
                f"GROUP BY account_id",
                (*acct_ids, year_prefix),
            ).fetchall()
            txn_counts = {r[0]: r[1] for r in txn_rows}

    not_open_yet = _accounts_opened_after(acct_ids, last_period)
    with get_conn() as conn:  # C-36: months inside a statement that ends later
        combined = dict(conn.execute(
            "SELECT account_id, statement_period FROM account_snapshots"
            " WHERE period_start <= ? AND statement_period > ?",
            (last_period, last_period)).fetchall())
    for s in skipped:
        acct_id = s.get("account_id")
        if not acct_id:
            real_gaps.append(s)
            continue
        snap_n = snap_counts.get(acct_id, 0)
        txn_n = txn_counts.get(acct_id, 0)
        if snap_n == 0 and txn_n == 0:
            # Account not open during this fiscal year — annotate the
            # coverage manifest and drop from the raise-worthy list.
            s["reason"] = f"account inactive in FY{fiscal_year} (0 snapshots, 0 txns)"
            continue
        if acct_id in not_open_yet:
            s["reason"] = f"account opened after {last_period}"
            continue
        if acct_id in combined:
            s["reason"] = (f"no balance for {last_period}: one statement covers it together "
                           f"with {combined[acct_id]}; use that month-end")
        real_gaps.append(s)

    # Update the coverage manifest so downstream consumers see the refined
    # classification without losing audit trail.
    bs.coverage["skipped_snapshots"] = real_gaps + [
        s for s in skipped if s not in real_gaps
    ]

    if real_gaps:
        first = real_gaps[0]
        raise AggregationGap(
            last_period,
            first.get("account_id", "unknown"),
            first.get("reason", "account snapshot missing"),
        )
    return bs


# Long-term capital gain (4011) / loss (5075). These are Schedule K items only and must
# never also flow into ordinary income or deductions (they used to, via the "4"/"5" prefix
# fall-through in generate_form_1065 — double count).
LTCG_CODES = frozenset({"4011", "5075"})


def _compute_net_ltcg(txns) -> Decimal:
    """Compute net long-term capital gain from classified transactions."""
    total = Decimal("0")
    for t in txns:
        if t.is_transfer or not t.coa_code:
            continue
        if t.coa_code in LTCG_CODES:
            total += Decimal(str(t.amount))
    return total


def generate_form_1065(
    fiscal_year: int,
    through_period: str | None = None,
    *,
    allow_partial: bool = False,
) -> Form1065:
    """Form 1065 figures for the fiscal year.

    ``through_period`` ("YYYY-MM") restricts income/deductions to statements up to and
    including that month — used for quarter-to-date tax estimates.  ``None`` = full year.

    Q-05 completeness gate: a full-year call (``through_period=None``) raises
    ``IncompleteYearError`` when the year is not fully covered, unless
    ``allow_partial=True`` (figures are then computed from whatever is imported and the
    result has ``provisional=True``).
    """
    from ledger_agent.core.database import init_db

    init_db()
    entity, periods = _entity_and_periods(fiscal_year)
    if not periods:
        raise ValueError(f"No statement data found for fiscal year {fiscal_year}.")
    provisional = False
    if through_period is None:
        from ledger_agent.core.accounting.period_coverage import compute_period_coverage

        if not compute_period_coverage(entity.id, fiscal_year).is_full_year:
            if not allow_partial:
                raise IncompleteYearError(INCOMPLETE_YEAR_MESSAGE)
            provisional = True
    txns = _transactions_for_year(fiscal_year)
    if through_period is not None:
        if not through_period.startswith(f"{fiscal_year}-"):
            raise ValueError(f"through_period {through_period!r} outside fiscal year {fiscal_year}.")
        txns = [t for t in txns if (t.statement_period or "") <= through_period]

    # R-06: one shared P&L (accounting/pnl.py) also feeds the balance sheet.
    from ledger_agent.core.accounting.pnl import compute_pnl

    pnl = compute_pnl(txns)
    income = pnl.revenue
    deductions = pnl.deductions
    cogs = pnl.cogs
    inv_interest = pnl.inv_interest
    net_stcg = pnl.stcg
    dividends = pnl.dividends
    interest = pnl.interest_income

    # W16: apply wash-sale disallowances. Preference order:
    #   1. private/wash_sale_adjustments.csv  (authoritative — from 1099-B)
    #   2. computed from own ledger (SELL@loss + position deltas ±30d)
    #   3. zero (WARNING logged by the module)
    # C-10: each disallowed loss goes back to the line its loss was booked on —
    # long-term (5075) → net LTCG, short-term / term_unknown → net STCG.
    from ledger_agent.core.accounting.wash_sale import disallowed_by_term
    ws_short, ws_long = disallowed_by_term(
        entity_id=entity.id,
        fiscal_year=fiscal_year,
    )
    if through_period is not None and not through_period.endswith("-12"):
        # Annual 1099-B wash-sale figures cannot be apportioned to a partial year.
        ws_short = ws_long = Decimal("0")

    gross_pft = income - cogs
    ordinary = gross_pft - deductions
    net_ltcg = pnl.ltcg
    if ws_short:
        net_stcg += ws_short
        log.info("W16 wash-sale disallowance applied to net_stcg")
    if ws_long:
        net_ltcg += ws_long
        log.info("W16 wash-sale disallowance applied to net_ltcg")

    from ledger_agent.core.accounting.pnl import deduction_lines

    ded_lines, ded_other = deduction_lines(pnl.by_code)
    f = Form1065(
        fiscal_year=fiscal_year,
        entity_name=entity.name,
        ein_masked=entity.ein_masked or "",
        total_income=income,
        total_deductions=deductions,
        ordinary_business_income=ordinary,
        net_short_term_capital_gain=net_stcg,
        net_long_term_capital_gain=net_ltcg,
        dividend_income=dividends,
        interest_income=interest,
        partner_ids=list(PARTNERS.keys()),
        cost_of_goods_sold=cogs,
        gross_profit=gross_pft,
        investment_interest_expense=inv_interest,
        provisional=provisional,
        deduction_lines=ded_lines,
        other_deductions_detail=ded_other,
    )
    log.info("Form1065 %d computed", fiscal_year)
    log.debug(
        "Form1065 %d: income=%s cogs=%s gross_pft=%s deductions=%s ordinary=%s stcg=%s ltcg=%s",
        fiscal_year, income, cogs, gross_pft, deductions, ordinary, net_stcg, net_ltcg,
    )
    return f


def _allocate_exact(
    total: Decimal, pcts: dict[str, Decimal], *, exact: bool
) -> dict[str, Decimal]:
    """Split ``total`` by ``pcts`` in whole cents.

    Deterministic order: partner keys sorted ascending; every partner but the last is
    rounded to the cent, and the LAST partner takes the remainder so the parts sum to
    ``total`` (rounded to the cent) exactly.  When ``exact`` is False (percentages do not
    do not total one, a configuration error the self-audit reports) plain per-partner rounding
    is used so the mismatch stays visible instead of being absorbed.
    """
    cent = Decimal("0.01")
    keys = sorted(pcts)
    out = {k: (total * pcts[k]).quantize(cent) for k in keys}
    if exact and keys:
        out[keys[-1]] = total.quantize(cent) - sum((out[k] for k in keys[:-1]), Decimal("0"))
    return out


def _allocate_distributions(
    fiscal_year: int, total: Decimal, cap_map: dict[str, Decimal], cap_exact: bool
) -> tuple[dict[str, Decimal], str]:
    """C-17: split the year's 3040 total across partners, preferring attribution.

    Rows tagged ``partner:<id>`` (known partner) go to that partner exactly; the
    untagged remainder is allocated by ``capital_pct`` (R-05 penny rule).  Parts sum to
    ``total``.  Basis: ``attributed`` / ``partially_attributed`` / ``allocated_by_capital_pct``.
    """
    from ledger_agent.core.intelligence.owner_draws import partner_tag

    cent = Decimal("0.01")
    tagged = {k: Decimal("0") for k in cap_map}
    n_tagged = n_rows = 0
    for t in _transactions_for_year(fiscal_year):
        if t.is_transfer or t.coa_code != "3040":
            continue
        n_rows += 1
        pid = partner_tag(t)
        if pid in tagged:
            tagged[pid] -= Decimal(str(t.amount))
            n_tagged += 1
    if n_tagged == 0:
        return _allocate_exact(total, cap_map, exact=cap_exact), "allocated_by_capital_pct"
    tagged = {k: v.quantize(cent) for k, v in tagged.items()}
    rest = total.quantize(cent) - sum(tagged.values(), Decimal("0"))
    if n_tagged == n_rows and rest == 0:
        return tagged, "attributed"
    alloc = _allocate_exact(rest, cap_map, exact=cap_exact)
    out = {k: tagged[k] + alloc[k] for k in cap_map}
    return out, ("attributed" if n_tagged == n_rows else "partially_attributed")


def generate_k1(
    fiscal_year: int, partner_id: str, *, allow_partial: bool = False
) -> ScheduleK1:
    """Schedule K-1 for one partner.  Refuses an incomplete year like ``generate_form_1065``
    (``IncompleteYearError``) unless ``allow_partial=True`` (result ``provisional=True``)."""
    # Re-read PARTNERS each call so env-var overrides are picked up at runtime
    partners = _build_partners()
    key = partner_id.lower().strip()
    if key not in partners:
        # Fixed message: never echo the caller's value.
        raise ValueError("Unknown partner_id")
    name, capital_pct, pl_pct = partners[key]
    f = generate_form_1065(fiscal_year, allow_partial=allow_partial)

    tol = Decimal("0.0001")
    pl_map = {k: v[2] for k, v in partners.items()}
    cap_map = {k: v[1] for k, v in partners.items()}
    pl_exact = abs(sum(pl_map.values(), Decimal("0")) - 1) <= tol
    cap_exact = abs(sum(cap_map.values(), Decimal("0")) - 1) <= tol

    def share(total: Decimal) -> Decimal:
        return _allocate_exact(total, pl_map, exact=pl_exact)[key]

    draws = _owner_distributions_total(fiscal_year)
    dist_map, dist_basis = _allocate_distributions(fiscal_year, draws, cap_map, cap_exact)

    return ScheduleK1(
        fiscal_year=fiscal_year,
        partner_id=partner_id,
        partner_name=name,
        capital_pct=capital_pct,
        profit_loss_pct=pl_pct,
        ordinary_income_loss=share(f.ordinary_business_income),
        net_stcg=share(f.net_short_term_capital_gain),
        net_ltcg=share(f.net_long_term_capital_gain),
        dividend_income=share(f.dividend_income),
        interest_income=share(f.interest_income),
        distributions=dist_map[key],
        distributions_entity_total=draws.quantize(Decimal("0.01")),
        distributions_basis=dist_basis,
        provisional=f.provisional,
    )


def _equity_rollforward_components(fiscal_year: int, bs=None):
    """R-04: components of the year's equity roll-forward, or ``(None, reason)``.

    opening = prior-year-end assets - liabilities (balance-sheet builder, prior year's best
    snapshot period); NI is the balance sheet's own NI (R-06 will unify it with the 1065);
    contributions = 3010 rows for the year; distributions = R-05's 3040 total (positive);
    closing = year-end assets - liabilities.  Read-only; no change to how RE is computed.
    """
    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder

    entity, periods = _entity_and_periods(fiscal_year)
    if not periods:
        return None, "No statement data for this year."
    prior = _best_snapshot_period(fiscal_year - 1)
    if not prior:
        return None, "No prior-year balance data to open from."
    opening_bs = BalanceSheetBuilder(entity.id, prior).build()
    if not opening_bs.coverage["consumed_snapshots"]:
        return None, "No prior-year balance data to open from."
    if bs is None:
        last = _best_snapshot_period(fiscal_year) or periods[-1]
        bs = BalanceSheetBuilder(entity.id, last, pl_periods=periods).build()
    contributions = sum(
        (Decimal(str(t.amount)) for t in _transactions_for_year(fiscal_year)
         if t.coa_code == "3010"),
        Decimal("0"),
    )
    cent = Decimal("0.01")
    opening = (opening_bs.total_assets - opening_bs.total_liabilities).quantize(cent)
    closing = (bs.total_assets - bs.total_liabilities).quantize(cent)
    ni = bs.net_income.quantize(cent)
    contributions = contributions.quantize(cent)
    distributions = _owner_distributions_total(fiscal_year).quantize(cent)
    unrealised, method = _unrealised_market_movement(
        entity.id, prior, _best_snapshot_period(fiscal_year) or periods[-1], fiscal_year
    )
    unrealised = unrealised.quantize(cent)
    expected = opening + ni + contributions - distributions + unrealised
    return {
        "opening_equity": opening, "net_income": ni, "contributions": contributions,
        "distributions": distributions, "unrealised_market_movement": unrealised,
        "unrealised_method": method, "expected_closing": expected,
        "closing_equity": closing, "unexplained": (closing - expected).quantize(cent),
    }, ""


def _equity_uncounted_by_class(fiscal_year: int) -> list[tuple[str, int, Decimal]]:
    """R-20: (class, rows, signed sum) of the year's rows that feed no roll-forward component.

    Counted rows are 3010 / 3040 and non-transfer 4xxx / 5xxx.  Transfer legs that have
    their opposite leg in another account net to zero and are left out; same-account
    reversals (C-27) are their own class.  Only non-empty classes.  Read-only.
    """
    from dataclasses import replace

    from ledger_agent.core.accounting.self_audit import same_account_reversals
    from ledger_agent.core.database import AccountRepo
    from ledger_agent.core.intelligence.owner_draws import OWNER_DRAW_CANDIDATE_TAG
    from ledger_agent.core.intelligence.reconciler import matched_leg_ids, reconcile
    from ledger_agent.core.models import TransactionType

    entity, _periods = _entity_and_periods(fiscal_year)
    account_ids = {a.id for a in AccountRepo.list_for_entity(entity.id)}
    txns = _transactions_for_year(fiscal_year)
    # reconcile pairs by type; type each transfer leg by its sign (copies only).
    legs = [replace(t, transaction_type=TransactionType.TRANSFER_OUT if t.amount < 0
                    else TransactionType.TRANSFER_IN) for t in txns if t.is_transfer]
    paired = set(matched_leg_ids(reconcile(legs)[0]))
    reversed_ids = {t.id for pair in same_account_reversals(
        [t for t in legs if t.id not in paired]) for t in pair}

    classes = ("transfer_unpaired", "transfer_reversal", "owner_draw_candidate", "1xxx", "2xxx", "9999", "other")
    amounts: dict[str, list[Decimal]] = {c: [] for c in classes}
    for t in txns:
        code = t.coa_code or ""
        if (t.account_id not in account_ids or code in ("3010", "3040")
                or (not t.is_transfer and code.startswith(("4", "5")))):
            continue
        if t.is_transfer:
            if t.id in paired:
                continue
            name = "transfer_reversal" if t.id in reversed_ids else "transfer_unpaired"
        elif OWNER_DRAW_CANDIDATE_TAG in (t.tags or []):
            name = "owner_draw_candidate"
        elif code == "9999":
            name = code
        else:
            name = {"1": "1xxx", "2": "2xxx"}.get(code[:1], "other")
        amounts[name].append(Decimal(str(t.amount)))
    cent = Decimal("0.01")
    return [(c, len(a), sum(a, Decimal("0")).quantize(cent)) for c, a in amounts.items() if a]


def _unrealised_market_movement(
    entity_id: str, opening_period: str, closing_period: str, fiscal_year: int
) -> tuple[Decimal, str]:
    """R-11: the year's unrealised market movement on brokerage holdings.

    ``cost_basis`` method (every position at both period-ends has a cost basis): change in
    the positions' unrealised gain (market value - cost basis), i.e. (end MV - start MV)
    - (buys at cost - cost basis of sells).  Realised gains are already in NI (4010/4011/
    5070/5075 rows), so a sale moves value out of "unrealised" without double counting.
    ``approximate`` method (a position lacks cost basis): change in brokerage net asset
    value (gross - margin loan) minus EVERY row booked in the brokerage accounts for the
    year (realised P&L, income, transfers in/out), so what is left is value change that no
    row explains.  ``none``: no brokerage data.  A missing snapshot counts as zero, matching
    how the balance sheet treats it.  Read-only.
    """
    from ledger_agent.core.database import AccountRepo, PositionRepo, SnapshotRepo
    from ledger_agent.core.models import AccountType

    zero = Decimal("0")
    accts = [a for a in AccountRepo.list_for_entity(entity_id)
             if a.account_type in (AccountType.BROKERAGE, AccountType.MARGIN)]
    if not accts:
        return zero, "none"
    ids = {a.id for a in accts}
    rows_sum: dict[str, Decimal] = {i: zero for i in ids}
    for t in _transactions_for_year(fiscal_year):
        if t.account_id in ids:
            rows_sum[t.account_id] += Decimal(str(t.amount))

    def nav(snap) -> Decimal:
        if snap is None:
            return zero
        gross = snap.gross_asset_value or snap.ending_balance
        return gross + (snap.margin_balance or zero)  # margin balance is stored negative

    total = zero
    seen = False
    all_cost = True
    for a in accts:
        s0 = SnapshotRepo.get(a.id, opening_period)
        s1 = SnapshotRepo.get(a.id, closing_period)
        if s0 is None and s1 is None:
            continue
        seen = True
        pos0 = PositionRepo.list_for_period(a.id, opening_period) if s0 else []
        pos1 = PositionRepo.list_for_period(a.id, closing_period) if s1 else []
        allp = pos0 + pos1
        if allp and all(p.cost_basis is not None for p in allp):
            total += (sum((p.market_value - p.cost_basis for p in pos1), zero)
                      - sum((p.market_value - p.cost_basis for p in pos0), zero))
        else:
            all_cost = False
            total += nav(s1) - nav(s0) - rows_sum[a.id]
    if not seen:
        return zero, "none"
    return total, ("cost_basis" if all_cost else "approximate")


def partner_capital_rollforward(fiscal_year: int) -> dict | None:
    """R-04 Schedule M-2-style partner capital roll-forward (additive helper).

    Beginning capital by ``capital_pct``; + NI by ``profit_loss_pct``; + contributions by
    ``capital_pct`` (rows carry no partner); - distributions by ``capital_pct`` (R-05);
    + unrealised market movement by ``profit_loss_pct`` (R-11, follows
    profit sharing; it is not yet realised income) = ending.  Each column is allocated exactly (remainder cent to the last partner), so
    the partner columns sum to the entity roll-forward.  ``unexplained`` is the entity-level
    amount NOT attributed to any partner.  Returns None when there is no prior-year data.
    """
    comp, _reason = _equity_rollforward_components(fiscal_year)
    if comp is None:
        return None
    partners = _build_partners()
    tol = Decimal("0.0001")
    cap_map = {k: v[1] for k, v in partners.items()}
    pl_map = {k: v[2] for k, v in partners.items()}
    cap_exact = abs(sum(cap_map.values(), Decimal("0")) - 1) <= tol
    pl_exact = abs(sum(pl_map.values(), Decimal("0")) - 1) <= tol
    begin = _allocate_exact(comp["opening_equity"], cap_map, exact=cap_exact)
    ni = _allocate_exact(comp["net_income"], pl_map, exact=pl_exact)
    contrib = _allocate_exact(comp["contributions"], cap_map, exact=cap_exact)
    dist, dist_basis = _allocate_distributions(
        fiscal_year, comp["distributions"], cap_map, cap_exact
    )
    unreal = _allocate_exact(comp["unrealised_market_movement"], pl_map, exact=pl_exact)
    rows = {}
    for k in sorted(partners):
        rows[k] = {
            "beginning_capital": begin[k], "net_income_share": ni[k],
            "contributions": contrib[k], "distributions": dist[k],
            "unrealised_market_movement": unreal[k],
            "ending_capital": begin[k] + ni[k] + contrib[k] - dist[k] + unreal[k],
        }
    return {
        "fiscal_year": fiscal_year,
        "partners": rows,
        "entity": {k: v for k, v in comp.items()},
        "basis": {"beginning": "capital_pct", "net_income": "profit_loss_pct",
                  "contributions": "capital_pct", "distributions": dist_basis,
                  "unrealised_market_movement": "profit_loss_pct"},
    }


def _owner_distributions_total(fiscal_year: int) -> Decimal:
    """Net owner draws for the year as a positive number (coa 3040, non-transfer rows)."""
    total = Decimal("0")
    for t in _transactions_for_year(fiscal_year):
        if t.is_transfer or t.coa_code != "3040":
            continue
        total -= Decimal(str(t.amount))
    return total


def record_pte_payment(
    fiscal_year: int,
    quarter: str,
    amount: Decimal | str | float,
    paid_on: str | None = None,
    source: str = "manual",
) -> dict:
    """Record an entity-level external PTE tax payment (W31 / T7)."""
    from ledger_agent.core.database import EntityRepo, PTEPaymentRepo, init_db

    init_db()
    q_norm = quarter.strip().upper()
    if q_norm not in ("Q1", "Q2", "Q3", "Q4"):
        raise ValueError(f"quarter must be one of Q1, Q2, Q3, Q4; got {quarter!r}")
    amt_dec = Decimal(str(amount)).quantize(Decimal("0.01"))
    if amt_dec < Decimal("0"):
        raise ValueError(f"amount must be non-negative; got {amount!r}")

    entities = EntityRepo.list_all()
    if not entities:
        raise ValueError("No entities found in database — run import_statements() first.")
    try:
        entity, _ = _entity_and_periods(fiscal_year)
    except Exception:
        entity = entities[0]

    rec = PTEPaymentRepo.upsert(
        entity_id=entity.id,
        fiscal_year=fiscal_year,
        quarter=q_norm,
        amount=amt_dec,
        paid_on=paid_on,
        source=source,
    )
    try:
        from ledger_agent.core.audit import audit

        audit(
            "pte.payment_recorded",
            entity_id=entity.id,
            fiscal_year=fiscal_year,
            quarter=q_norm,
            amount=str(amt_dec),
            paid_on=paid_on,
            source=source,
        )
    except Exception as aud_exc:
        log.debug("Audit emission skipped for pte.payment_recorded: %s", aud_exc)
    return rec


def _installment_status(paid: Decimal, required: Decimal) -> str:
    """paid ≥ required → paid; 0 < paid < required → partial; else unpaid."""
    if paid <= 0:
        return "unpaid" if required > 0 else "not_required"
    return "paid" if paid >= required else "partial"


def pte_estimate(fiscal_year: int, basis: str = "auto") -> PTEEstimate:
    """Entity-level state PTET estimate for the fiscal year (owner decision D1, card Q-04).

    ``total_annual_tax`` = FI_STATE_TAX_RATE × entity taxable income (ordinary business
    income + net ST/LT capital gain + dividends + interest − investment interest, floored
    at 0).  Partners' individual estimated taxes are not included.

    ``basis="auto"`` (default) looks at which months have statements for EVERY active
    account (accounting/period_coverage.py):

    * all 12 months complete → full-year figures;
    * otherwise → income through the last fully-covered quarter (or, before Q1 is
      complete, through the last fully-covered month), annualized to project the year.
      Partially imported months are excluded so they cannot distort the estimate.

    ``basis="full_year"`` forces the old behaviour (every imported month, no annualizing).
    """
    from ledger_agent.core.accounting.period_coverage import compute_period_coverage
    from ledger_agent.core.accounting.tax_estimator import TaxEstimator, entity_taxable_income
    from ledger_agent.core.database import PTEPaymentRepo, init_db

    if basis not in ("auto", "full_year"):
        raise ValueError("basis must be 'auto' or 'full_year'")
    init_db()
    entity, periods = _entity_and_periods(fiscal_year)
    if not periods:
        raise ValueError(f"No data for fiscal year {fiscal_year}.")

    cov = compute_period_coverage(entity.id, fiscal_year)
    eff_basis = "full_year" if basis == "full_year" or cov.is_full_year else cov.basis
    if eff_basis == "insufficient_data":
        raise ValueError(
            f"No fully-covered month in {fiscal_year}: every active account needs a statement "
            "for January that matches the books before an estimate can be made."
        )
    through = None if eff_basis == "full_year" else cov.through_period
    months = 12 if through is None else cov.through_month
    annualize = (Decimal(12) / Decimal(months)) if months < 12 else Decimal("1")

    f = generate_form_1065(fiscal_year, through_period=through, allow_partial=True)
    estimator = TaxEstimator(entity.name, fiscal_year)
    # Q-04 / owner decision D1: entity-level state PTET only.  Schedule K portfolio items
    # always count (they used to be dropped whenever ordinary income was positive).
    taxable_base = entity_taxable_income(
        ordinary_business_income=f.ordinary_business_income,
        net_short_term_capital_gain=f.net_short_term_capital_gain,
        net_long_term_capital_gain=f.net_long_term_capital_gain,
        dividend_income=f.dividend_income,
        interest_income=f.interest_income,
        investment_interest_expense=f.investment_interest_expense,
    )
    raw = estimator.estimate_entity_ptet(taxable_base, annualize_factor=annualize)

    recorded_rows = PTEPaymentRepo.list_for_year(entity.id, fiscal_year)

    def _from_statement(row: dict) -> bool:
        return str(row.get("source") or "").startswith("statement:")

    # Q-03: a manual entry wins.  A quarter with any manual row ignores its
    # statement-linked rows, whichever was recorded first, so nothing counts twice.
    manual_quarters = {
        str(r.get("quarter", "")).upper() for r in recorded_rows if not _from_statement(r)
    }
    paid_by_quarter: dict[str, Decimal] = {}
    for r in recorded_rows:
        q = str(r.get("quarter", "")).upper()
        if _from_statement(r) and q in manual_quarters:
            continue
        paid_by_quarter[q] = paid_by_quarter.get(q, Decimal("0.00")) + Decimal(
            str(r.get("amount", "0"))
        )
    paid_ytd = sum(paid_by_quarter.values(), Decimal("0.00")).quantize(Decimal("0.01"))
    remaining_balance = max(raw.total_annual_tax - paid_ytd, Decimal("0.00")).quantize(
        Decimal("0.01")
    )

    notes_list = list(raw.notes) if isinstance(raw.notes, list) else ([raw.notes] if raw.notes else [])
    quarters_done = 4 if eff_basis == "full_year" else (months // 3)
    required_to_date = (raw.total_annual_tax / 4 * quarters_done).quantize(Decimal("0.01"))
    if eff_basis != "full_year":
        notes_list.insert(
            0,
            f"Basis: {eff_basis} through {through} ({months} of 12 months fully covered); "
            f"annual figures are projected ×{annualize.quantize(Decimal('0.01'))}. "
            "Import the missing statements, or correct those that do not match, "
            "for full-year figures.",
        )
    if paid_ytd > 0:
        notes_list.append(
            f"Recorded external PTE payments YTD: ${paid_ytd:,.2f}; "
            f"remaining estimated balance: ${remaining_balance:,.2f}"
        )
    notes_str = "; ".join(notes_list)
    return PTEEstimate(
        fiscal_year=fiscal_year,
        net_income=raw.net_income,
        total_annual_tax=raw.total_annual_tax,
        effective_rate=raw.effective_rate,
        quarterly_payment=(raw.total_annual_tax / 4).quantize(Decimal("0.01")),
        quarterly_payments=[
            {
                "quarter": p.quarter,
                "due_date": p.due_date,
                "amount": float(p.amount),
                "paid_amount": float(paid_by_quarter.get(p.quarter, Decimal("0.00"))),
                "status": _installment_status(
                    paid_by_quarter.get(p.quarter, Decimal("0.00")), p.amount
                ),
            }
            for p in raw.quarterly_payments
        ],
        paid_ytd=paid_ytd,
        remaining_balance=remaining_balance,
        notes=notes_str,
        basis=eff_basis,
        through_period=through or f"{fiscal_year}-12",
        months_covered=months,
        ytd_net_income=Decimal(taxable_base).quantize(Decimal("0.01")),
        required_to_date=required_to_date,
        missing_statements={k: v for k, v in cov.missing.items() if v},
    )


@dataclass
class CustomerSummary:
    """Customer-readable outcome summary (W27 contract).

    All surfaces (CLI, MCP, Webapp) render this single object.
    Shape follows docs/customer-summary-contract.md.
    """
    fiscal_year: int
    period_covered: str
    profit_or_loss: dict
    growth_signal: dict
    balance_sheet_health: dict
    pte_due_signal: dict
    tax_due_signal: dict
    confidence_flags: list[str]
    next_actions: list[str]
    disclaimer: str = NOT_TAX_ADVICE_DISCLAIMER


def _wash_sale_csv_present() -> bool:
    """Return True if a wash-sale adjustment CSV is reachable (env-var or default path)."""
    env_path = os.environ.get("FI_WASH_SALE_CSV", "").strip()
    if env_path and Path(env_path).exists():
        return True
    default = Path(__file__).resolve().parents[2] / "private" / "wash_sale_adjustments.csv"
    return default.exists()


def _is_year_end_period(period: str, fiscal_year: int) -> bool:
    return period == f"{fiscal_year}-12"


def _has_material_snapshot_gap(skipped: list[dict], period: str) -> bool:
    if not skipped:
        return False
    from ledger_agent.core.database import get_conn

    account_ids = [s.get("account_id") for s in skipped if s.get("account_id")]
    if not account_ids:
        return False

    qmarks = ",".join("?" * len(account_ids))
    params = [period, *account_ids]
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) FROM transactions "
            f"WHERE statement_period = ? AND account_id IN ({qmarks})",
            params,
        ).fetchone()
    return bool(row and row[0] > 0)


def _best_snapshot_period(fiscal_year: int) -> str | None:
    from ledger_agent.core.database import get_conn, init_db
    init_db()
    prefix = f"{fiscal_year}-%"
    with get_conn() as conn:
        row = conn.execute(
            "SELECT statement_period, COUNT(*) AS n FROM account_snapshots "
            "WHERE statement_period LIKE ? GROUP BY statement_period "
            "ORDER BY n DESC, statement_period DESC LIMIT 1",
            (prefix,),
        ).fetchone()
    return row[0] if row else None


def _resolve_as_of_date(
    as_of: date | str | None,
    latest_period: str | None,
    fiscal_year: int,
) -> date | None:
    if as_of is not None:
        if hasattr(as_of, "date") and callable(as_of.date):
            return as_of.date()
        if isinstance(as_of, date):
            return as_of
        if isinstance(as_of, str) and as_of.strip():
            as_of_clean = as_of.strip()
            try:
                return date.fromisoformat(as_of_clean)
            except ValueError:
                parts = as_of_clean.split("-")
                if len(parts) == 2:
                    try:
                        y, m = int(parts[0]), int(parts[1])
                        _, last_day = calendar.monthrange(y, m)
                        return date(y, m, last_day)
                    except (ValueError, IndexError) as exc:
                        log.debug(
                            "Unable to parse as_of '%s'; falling back to env/period.",
                            as_of_clean,
                            exc_info=exc,
                        )

    env_key = "_".join(["FI", "AS", "OF", "DATE"])
    env_as_of = os.environ.get(env_key, "").strip()
    if env_as_of:
        try:
            return date.fromisoformat(env_as_of)
        except ValueError:
            parts = env_as_of.split("-")
            if len(parts) == 2:
                try:
                    y, m = int(parts[0]), int(parts[1])
                    _, last_day = calendar.monthrange(y, m)
                    return date(y, m, last_day)
                except (ValueError, IndexError) as exc:
                    log.debug(
                        "Unable to parse %s '%s'; falling back to latest_period.",
                        env_key,
                        env_as_of,
                        exc_info=exc,
                    )

    if latest_period:
        try:
            parts = latest_period.split("-")
            if len(parts) >= 2:
                y, m = int(parts[0]), int(parts[1])
                _, last_day = calendar.monthrange(y, m)
                return date(y, m, last_day)
        except (ValueError, IndexError) as exc:
            log.debug(
                "Unable to parse latest_period '%s'; falling back to fiscal year end.",
                latest_period,
                exc_info=exc,
            )

    return date(fiscal_year, 12, 31)


def _overdue_pte_quarters(pte: PTEEstimate, fiscal_year: int, as_of_date: date | None) -> list[str]:
    """Quarters whose due date is before as_of_date and that are not fully paid."""
    if pte.total_annual_tax <= 0 or as_of_date is None:
        return []
    from ledger_agent.core.accounting.tax_estimator import get_quarterly_due_date

    out = []
    for q_entry in pte.quarterly_payments:
        q = q_entry.get("quarter")
        if q_entry.get("status") in ("unpaid", "partial") and get_quarterly_due_date(
            q, fiscal_year
        ) < as_of_date:
            out.append(q)
    return out


def _compute_next_pte_due(
    pte: PTEEstimate,
    fiscal_year: int,
    as_of_date: date | None,
) -> str:
    if pte.total_annual_tax <= 0 or as_of_date is None:
        return "N/A"

    from ledger_agent.core.accounting.tax_estimator import (
        QUARTERLY_DUE_DATES,
        get_quarterly_due_date,
    )

    for q in ("Q1", "Q2", "Q3", "Q4"):
        q_entry = next((p for p in pte.quarterly_payments if p.get("quarter") == q), None)
        if q_entry and q_entry.get("status") in ("paid", "not_required"):
            continue
        due_d = get_quarterly_due_date(q, fiscal_year)
        if due_d >= as_of_date:
            if q_entry and q_entry.get("due_date"):
                return str(q_entry["due_date"])
            return QUARTERLY_DUE_DATES.get(q, "N/A")

    return "N/A"


def build_customer_summary(
    fiscal_year: int,
    as_of: date | str | None = None,
) -> CustomerSummary:
    from ledger_agent.core.database import init_db

    init_db()
    entity, periods = _entity_and_periods(fiscal_year)
    if not periods:
        raise ValueError(f"No statement data for fiscal year {fiscal_year}.")

    latest_period = periods[-1]
    best_period = _best_snapshot_period(fiscal_year) or latest_period

    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder

    bs = BalanceSheetBuilder(entity.id, best_period, pl_periods=periods).build()
    f1065 = generate_form_1065(fiscal_year, allow_partial=True)
    pte = pte_estimate(fiscal_year)

    obi = f1065.ordinary_business_income
    if obi > 0:
        pl_status, pl_signal = "profit", "positive"
    elif obi < 0:
        pl_status, pl_signal = "loss", "negative"
    else:
        pl_status, pl_signal = "break_even", "neutral"

    profit_or_loss = {
        "status": pl_status,
        "signal": pl_signal,
        "ordinary_business_income": str(obi.quantize(Decimal("0.01"))),
    }

    if bs.net_income > 0:
        growth_status = "growing"
    elif bs.net_income < 0:
        growth_status = "contracting"
    else:
        growth_status = "flat"

    growth_signal = {
        "status": growth_status,
        "basis": "net_income",
        "note": (
            f"Net income is {'+' if bs.net_income >= 0 else ''}"
            f"{float(bs.net_income):,.2f} for {fiscal_year}"
        ),
    }

    raw_skipped = bs.coverage.get("skipped_snapshots", [])
    skipped: list[dict] = []
    if raw_skipped:
        from ledger_agent.core.database import get_conn

        year_prefix = f"{fiscal_year}-%"
        acct_ids = list({s.get("account_id") for s in raw_skipped if s.get("account_id")})
        snap_counts: dict[str, int] = {}
        txn_counts: dict[str, int] = {}
        if acct_ids:
            placeholders = ",".join("?" for _ in acct_ids)
            with get_conn() as conn:
                snap_rows = conn.execute(
                    f"SELECT account_id, COUNT(*) FROM account_snapshots "
                    f"WHERE account_id IN ({placeholders}) AND statement_period LIKE ? "
                    f"GROUP BY account_id",
                    (*acct_ids, year_prefix),
                ).fetchall()
                snap_counts = {r[0]: r[1] for r in snap_rows}
                txn_rows = conn.execute(
                    f"SELECT account_id, COUNT(*) FROM transactions "
                    f"WHERE account_id IN ({placeholders}) AND statement_period LIKE ? "
                    f"GROUP BY account_id",
                    (*acct_ids, year_prefix),
                ).fetchall()
                txn_counts = {r[0]: r[1] for r in txn_rows}
        for s in raw_skipped:
            aid = s.get("account_id")
            if aid and snap_counts.get(aid, 0) == 0 and txn_counts.get(aid, 0) == 0:
                continue
            skipped.append(s)

    bs_status = "healthy" if bs.is_balanced and not skipped else "review_needed"
    balance_sheet_health = {
        "is_balanced": bs.is_balanced,
        "status": bs_status,
        "total_assets": str(bs.total_assets.quantize(Decimal("0.01"))),
        "total_liabilities": str(bs.total_liabilities.quantize(Decimal("0.01"))),
        "total_equity": str(bs.total_equity.quantize(Decimal("0.01"))),
        "period": best_period,
        "skipped_accounts": len(skipped),
    }

    as_of_date = _resolve_as_of_date(as_of, latest_period, fiscal_year)
    if pte.total_annual_tax > 0:
        pte_status = "likely_due" if pte.remaining_balance > 0 else "paid"
        next_due = _compute_next_pte_due(pte, fiscal_year, as_of_date) if pte.remaining_balance > 0 else "N/A"
    else:
        pte_status = "not_due"
        next_due = "N/A"

    pte_due_signal = {
        "status": pte_status,
        "annual_estimate": str(pte.total_annual_tax.quantize(Decimal("0.01"))),
        "paid_ytd": str(pte.paid_ytd.quantize(Decimal("0.01"))),
        "remaining_balance": str(pte.remaining_balance.quantize(Decimal("0.01"))),
        "next_due": next_due,
        # period basis: full_year | quarter_to_date | partial_quarter
        "basis": pte.basis,
        "through_period": pte.through_period,
        "months_covered": pte.months_covered,
        "required_to_date": str(pte.required_to_date.quantize(Decimal("0.01"))),
        "overdue_quarters": _overdue_pte_quarters(pte, fiscal_year, as_of_date),
    }

    tax_status = "likely_due" if pte.total_annual_tax > 0 else "not_due"
    tax_due_signal = {
        "status": tax_status,
        "basis": "pte_estimate",
        "note": (
            f"PTE annual estimate: {float(pte.total_annual_tax):,.2f}; "
            f"effective rate: {float(pte.effective_rate):.1f}%"
        ),
    }

    # G-01: CPA-style self-audit (run once per summary).
    audit_report = audit_year(fiscal_year)
    audit_status = audit_report.get("status", "pass")
    audit_problem_checks = [
        c["name"] for c in audit_report.get("checks", [])
        if c.get("status") == audit_status and audit_status in ("warn", "fail")
    ]

    # R-03: internal-transfer legs with no counterpart in another account (read-only;
    # only the count reaches the summary — no descriptions, dates or amounts).
    unmatched_transfer_legs = reconcile_year(fiscal_year).unmatched

    flags: list[str] = []
    _wash_csv_present = _wash_sale_csv_present()
    if f1065.net_short_term_capital_gain != 0 or f1065.net_long_term_capital_gain != 0:
        if not _wash_csv_present:
            if not _is_year_end_period(latest_period, fiscal_year):
                flags.append("PROVISIONAL_W16_MIDYEAR")
                flags.append("wash_sale_not_applied")
            else:
                flags.append("NOT_CLOSE_READY_W16")
                flags.append("wash_sale_not_applied")
    if skipped:
        if _has_material_snapshot_gap(skipped, best_period):
            flags.append("NOT_CLOSE_READY_W17")
        else:
            flags.append("PROVISIONAL_W17_STALE_ACCOUNT")
    if pte.basis != "full_year":
        # Tax figures cover only fully-documented months; the year cannot be closed.
        flags.append(f"PROVISIONAL_PERIOD_{pte.basis.upper()}")
    if pte_due_signal["overdue_quarters"]:
        flags.append("PTE_OVERDUE")
    if audit_status == "fail":
        flags.append("AUDIT_FAIL")
    elif audit_status == "warn":
        flags.append("AUDIT_WARN")
    if unmatched_transfer_legs:
        flags.append("UNMATCHED_TRANSFERS")
    flags.append("CLOSE_READY_W26")
    # AUDIT_WARN / UNMATCHED_TRANSFERS (both warnings) do not block close-readiness;
    # AUDIT_FAIL always does.
    if "AUDIT_FAIL" not in flags and all(
        f.startswith("CLOSE_READY") or f in ("AUDIT_WARN", "UNMATCHED_TRANSFERS")
        for f in flags
    ):
        flags.append("CLOSE_READY")

    next_actions: list[str] = []
    if "NOT_CLOSE_READY_W16" in flags:
        if "wash_sale_not_applied" in flags:
            next_actions.append(
                "Resolve W16: wash-sale CSV absent — capital gain/loss figures are estimates "
                "only (mid-year runs without a 1099-B cannot apply wash-sale adjustments). "
                "Provide private/wash_sale_adjustments.csv before CPA submission."
            )
        else:
            next_actions.append(
                "Resolve W16: provide private/wash_sale_adjustments.csv to adjust capital gains"
            )
    if "PROVISIONAL_W16_MIDYEAR" in flags:
        next_actions.append(
            "Mid-year run: capital gains are provisional until year-end wash-sale details are available."
        )
    if "NOT_CLOSE_READY_W17" in flags:
        next_actions.append(
            f"Resolve W17: {len(skipped)} account(s) missing snapshots — "
            "run import with complete statements"
        )
    if "PROVISIONAL_W17_STALE_ACCOUNT" in flags:
        next_actions.append(
            f"Balance sheet uses available snapshots; {len(skipped)} stale account(s) had no activity in {best_period}."
        )
    if pte.basis != "full_year":
        n_missing = sum(len(v) for v in pte.missing_statements.values())
        next_actions.append(
            f"Tax figures are {pte.basis.replace('_', '-')} through {pte.through_period} "
            f"({pte.months_covered}/12 months complete for every account). "
            f"Import the {n_missing} missing monthly statement(s) to get full-year figures."
        )
    if pte_due_signal["overdue_quarters"]:
        next_actions.append(
            "Overdue estimated tax installment(s): "
            + ", ".join(pte_due_signal["overdue_quarters"])
            + " — not fully paid by their due date."
        )
    if audit_status == "fail":
        next_actions.append(
            "Self-audit FAILED: " + ", ".join(audit_problem_checks)
            + " — run `ledger audit " + str(fiscal_year) + "` and resolve before filing."
        )
    elif audit_status == "warn":
        next_actions.append(
            "Self-audit warnings: " + ", ".join(audit_problem_checks)
            + " — run `ledger audit " + str(fiscal_year) + "` to review."
        )
    if unmatched_transfer_legs:
        next_actions.append(
            f"{unmatched_transfer_legs} internal transfer leg(s) have no matching "
            "counterpart — check the other account's statement or whether it is a "
            "third-party payment."
        )
    if pte_status == "likely_due" and next_due != "N/A":
        next_actions.append(
            f"Estimated quarterly tax payment due: {next_due}"
        )
    if not next_actions:
        next_actions.append("Review outputs with CPA before filing Form 1065")

    return CustomerSummary(
        fiscal_year=fiscal_year,
        period_covered=f"{fiscal_year}-01..{latest_period}",
        profit_or_loss=profit_or_loss,
        growth_signal=growth_signal,
        balance_sheet_health=balance_sheet_health,
        pte_due_signal=pte_due_signal,
        tax_due_signal=tax_due_signal,
        confidence_flags=flags,
        next_actions=next_actions,
    )


def audit_year(fiscal_year: int) -> dict:
    """CPA-style self-audit of the fiscal year's figures (G-01).

    Thin wrapper over ``accounting.self_audit.run_self_audit``.  Returns
    ``{"fiscal_year", "status", "checks": [{name, status, summary, details}], "disclaimer"}``
    where ``status`` is the worst check status (``pass`` / ``warn`` / ``fail``).
    Details reference accounts by opaque id and type only.
    """
    from ledger_agent.core.accounting.self_audit import run_self_audit

    # Pass this module in, so self_audit never imports api (no import cycle).
    out = run_self_audit(fiscal_year, sys.modules[__name__]).to_dict()
    out["disclaimer"] = NOT_TAX_ADVICE_DISCLAIMER
    return out


def reconcile_year(
    fiscal_year: int, *, persist: bool = False, entity_id: str | None = None
) -> ReconcileReport:
    """Pair the active entity's internal-transfer legs for ``fiscal_year`` (R-03).

    Only legs of the entity picked by ``_entity_and_periods`` are read (ARCH-30), and
    two legs pair only when they sit in different accounts (see ``reconciler``).

    Read-only by default, so report paths (MCP, bridge, summary, parity tests) never
    write.  ``persist=True`` stores ``is_reconciled=1`` on both legs of every match.
    """
    from ledger_agent.core.database import TransactionRepo, init_db
    from ledger_agent.core.intelligence.reconciler import matched_leg_ids, reconcile

    init_db()
    if entity_id is not None:
        from ledger_agent.core.database import AccountRepo
        ids = [a.id for a in AccountRepo.list_for_entity(entity_id)]
        periods = [f"{fiscal_year}-{m:02d}" for m in range(1, 13)]
        txns = TransactionRepo.list_for_periods(periods, account_ids=ids) if ids else []
    else:
        txns = _transactions_for_year(fiscal_year)
    transfers = [t for t in txns if t.is_transfer]

    if not transfers:
        return ReconcileReport(fiscal_year=fiscal_year)

    matched_list, unmatched_txns = reconcile(transfers)
    if persist and matched_list:
        TransactionRepo.mark_reconciled(matched_leg_ids(matched_list))
    total_xfer = sum(abs(Decimal(str(t.amount))) for t in transfers)
    issues = [
        f"Unmatched transfer {t.date} {t.description!r} ${t.amount}"
        for t in unmatched_txns
    ]

    return ReconcileReport(
        fiscal_year=fiscal_year,
        matched=len(matched_list),
        unmatched=len(unmatched_txns),
        total_transfers=total_xfer,
        issues=issues,
    )


# ── C-20: re-apply current classification rules to already-imported rows ──────

_RECLASSIFY_EXCLUDED_TYPES = ("buy", "sell", "prior_period_adjustment")
_REVIEW_CODES = ("9000", "9999")  # C-22: review/suspense codes; reclassify never moves to them


def _sqlite_copy(src: Path, dest: Path) -> None:
    """Consistent copy of a SQLite file; the source is opened read-only."""
    import sqlite3

    dest.parent.mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(f"file:{src.resolve()}?mode=ro", uri=True)
    d = sqlite3.connect(str(dest))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def _reclassify_in_place(
    entity_id: str | None,
    fiscal_year: int | None,
    include_unversioned: bool,
    audit_changes: bool,
) -> dict:
    """Do the work against the DB selected by ``FI_DB_PATH`` (caller sets it)."""
    from collections import Counter
    from dataclasses import replace

    from ledger_agent.core.database import (
        AccountRepo,
        TransactionRepo,
        get_conn,
        init_db,
    )
    from ledger_agent.core.intelligence.classifier import (
        TRANSFER_CANDIDATE_TAG,
        classify_batch,
        is_holder_deposit,
    )
    from ledger_agent.core.intelligence.reconciler import reconcile
    from ledger_agent.core.models import TransactionType

    init_db()
    marks = ",".join("?" for _ in _RECLASSIFY_EXCLUDED_TYPES)
    where = [f"t.transaction_type NOT IN ({marks})"]
    params: list = list(_RECLASSIFY_EXCLUDED_TYPES)
    if entity_id:
        where.append("a.entity_id = ?")
        params.append(entity_id)
    if fiscal_year:
        where.append("t.statement_period LIKE ?")
        params.append(f"{int(fiscal_year)}%")
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT t.*, a.entity_id AS _entity FROM transactions t"
            " JOIN accounts a ON a.id = t.account_id WHERE " + " AND ".join(where)
            + " ORDER BY t.id",
            params,
        ).fetchall()
    selected = [(TransactionRepo._row_to_model(r), r["_entity"], r["classifier_version"])
                for r in rows]
    before = {t.id: (t.coa_code, t.is_transfer, tuple(t.tags)) for t, _, _ in selected}

    # Opposite-leg confirmation of the stored transfer flags, per entity (C-03 step 1).
    confirmed: set[str] = set()
    for ent in sorted({e for _, e, _ in selected if e}):
        ids = [a.id for a in AccountRepo.list_for_entity(ent)]
        legs = [
            replace(t, transaction_type=(TransactionType.TRANSFER_OUT if t.amount < 0
                                         else TransactionType.TRANSFER_IN))
            for t in TransactionRepo.list_transfer_legs(ids, TRANSFER_CANDIDATE_TAG)
            if t.is_transfer
        ]
        paired, _ = reconcile(legs)
        confirmed |= {t.id for m in paired for t in (m.outgoing, m.incoming)}

    skipped_manual = kept_confirmed = 0
    to_classify = []
    for txn, _ent, version in selected:
        # C-35 / D17: the parser used to pre-code these rows 4020; that is not a person's choice.
        old_precode = txn.coa_code == "4020" and is_holder_deposit(txn)
        if txn.coa_code and not version and not include_unversioned and not old_precode:
            skipped_manual += 1  # no classifier stamp: set by a person or the parser
            continue
        if txn.is_transfer and txn.id in confirmed:
            kept_confirmed += 1  # opposite leg exists: the flag stands
            continue
        to_classify.append(txn)
    snap_cols = ("coa_code", "coa_name", "classifier_version", "confidence",
                 "classification_lock_at", "is_transfer", "tags")
    snapshot: dict = {}
    if to_classify:
        with get_conn() as conn:
            for t in to_classify:
                snapshot[t.id] = tuple(conn.execute(
                    f"SELECT {', '.join(snap_cols)} FROM transactions WHERE id=?", (t.id,)
                ).fetchone())
    classify_batch(to_classify, reset_transfer=True, audit=audit_changes,
                   audit_source="c20_reclassify")

    # C-22: never demote.  A new review/suspense code (9999, or 9000 over a specific
    # code) loses information, so that row is restored exactly as it was.
    kept_demote = 0
    demote_pairs: Counter = Counter()
    if snapshot:
        with get_conn() as conn:
            for tx_id, old in snapshot.items():
                new_code = conn.execute(
                    "SELECT coa_code FROM transactions WHERE id=?", (tx_id,)
                ).fetchone()[0] or ""
                old_code = old[0] or ""
                if (old_code and new_code != old_code
                        and (new_code == "9999"
                             or (new_code == "9000" and old_code not in _REVIEW_CODES))):
                    conn.execute(
                        f"UPDATE transactions SET {', '.join(c + '=?' for c in snap_cols)}"
                        " WHERE id=?", (*old, tx_id))
                    kept_demote += 1
                    demote_pairs[f"{old_code}->{new_code}"] += 1

    # Transfer confirmation / PTET linking / reconciliation: the import-time hook.
    ents = sorted({e for _, e, _ in selected if e})
    years = {e: {int(fiscal_year)} for e in ents} if fiscal_year else None
    post = post_import(ents, years) if ents else {}

    with get_conn() as conn:
        after = {
            r["id"]: (r["coa_code"] or "", bool(r["is_transfer"]),
                      tuple(json.loads(r["tags"] or "[]")))
            for r in conn.execute("SELECT id, coa_code, is_transfer, tags FROM transactions")
        }
    pairs: Counter = Counter()
    t2f = f2t = tags_changed = changed = 0
    for tx_id, (c0, f0, g0) in before.items():
        c1, f1, g1 = after.get(tx_id, (c0, f0, g0))
        if (c1, f1, g1) == (c0, f0, g0):
            continue
        changed += 1
        if c1 != c0:
            pairs[f"{c0 or '-'}->{c1 or '-'}"] += 1
        t2f += int(f0 and not f1)
        f2t += int(f1 and not f0)
        tags_changed += int(g1 != g0)
    audit_after = None
    if not audit_changes and fiscal_year:
        try:
            aud = audit_year(int(fiscal_year))
            tm = next((c for c in aud["checks"] if c["name"] == "transfer_matching"), None)
            audit_after = {
                "status": str(aud["status"]),
                "transfer_matching": str(tm["status"]) if tm else "absent",
                "unmatched_legs": sum(
                    1 for d in (tm["details"] if tm else []) if d.get("kind") == "unmatched"),
            }
        except Exception:  # noqa: BLE001 - the audit line is informational
            audit_after = None
    return {
        "candidates": len(selected),
        "kept_demote": kept_demote,
        "kept_demote_pairs": dict(sorted(demote_pairs.items())),
        "audit_after": audit_after,
        "skipped_manual": skipped_manual,
        "kept_confirmed_transfer": kept_confirmed,
        "changed": changed,
        "code_changes": dict(sorted(pairs.items())),
        "flag_true_to_false": t2f,
        "flag_false_to_true": f2t,
        "tags_changed": tags_changed,
        "post_import": {k: sum(v.get(k, 0) for v in post.values())
                        for k in ("confirmed", "linked", "reconciled", "unmatched")},
    }


def reclassify_existing(
    entity_id: str | None = None,
    fiscal_year: int | None = None,
    apply: bool = False,
    db_path: Path | None = None,
    backup_dir: Path | None = None,
    include_unversioned: bool = False,
) -> dict:
    """C-20: re-apply the current classification and transfer rules to stored rows.

    Per row: ``classify_transaction`` (the import-time classifier) + the owner-draw
    rule, persisted with ``TransactionRepo.update_coa_with_meta``; then ``post_import``
    (transfer confirmation, PTET linking, reconciliation).  A stored ``is_transfer``
    flag survives only when an opposite leg exists (kept untouched) or the current rules
    re-derive it.  Rows with a code but no classifier stamp (set by a person or the
    parser) are skipped and counted as manual, unless ``include_unversioned``.
    C-22: a change that would demote a specific code to review/suspense (9999, or 9000)
    is not applied (counted as ``kept_demote``).  The schema cannot tell person-coded
    rows from parser-coded ones (neither writes a stamp or lock), so there is no split.

    Dry run (default) works on a throw-away copy of the DB, so the real file is only
    read.  ``apply`` first copies the DB to ``backup_dir`` (default ``data/backups``).
    The classifier memory is a temporary copy in both modes: this never teaches it.
    Only the local rule backend runs (no network).  Returns counts only.
    """
    import shutil
    import tempfile

    from ledger_agent.core.config import DATA_DIR
    from ledger_agent.core.database import _resolve_db_path
    from ledger_agent.core.intelligence import ai_backend
    from ledger_agent.core.intelligence import memory as mem_mod
    from ledger_agent.core.intelligence.ai_backend.local_backend import LocalBackend

    real = _resolve_db_path(db_path)
    if not real.is_file():
        raise FileNotFoundError("database file not found")
    prev_env = os.environ.get("FI_DB_PATH")
    prev_mem, prev_backend = mem_mod._memory, ai_backend._instance
    backup: Path | None = None
    with tempfile.TemporaryDirectory(prefix="c20_reclass_") as tmp:
        try:
            if apply:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                backup = (backup_dir or (DATA_DIR / "backups")) / f"{real.stem}-pre-c20-{stamp}.db"
                _sqlite_copy(real, backup)
                work = real
            else:
                work = Path(tmp) / "dryrun.db"
                _sqlite_copy(real, work)
            mem_file = Path(tmp) / "classification_memory.json"
            if Path(mem_mod.MEMORY_FILE).is_file():
                shutil.copy2(mem_mod.MEMORY_FILE, mem_file)
            mem_mod._memory = mem_mod.ClassificationMemory(mem_file)
            ai_backend._instance = LocalBackend()
            os.environ["FI_DB_PATH"] = str(work)
            result = _reclassify_in_place(entity_id, fiscal_year, include_unversioned, apply)
        finally:
            mem_mod._memory, ai_backend._instance = prev_mem, prev_backend
            if prev_env is None:
                os.environ.pop("FI_DB_PATH", None)
            else:
                os.environ["FI_DB_PATH"] = prev_env
    result["applied"] = bool(apply)
    result["backup_created"] = bool(backup and backup.is_file())
    result["backup_path"] = str(backup) if backup else None
    return result


# ── R-15: owner-run re-import of already-imported statements ──────────────────

_REIMPORT_KEEP_COLS = ("coa_code", "coa_name", "classifier_version", "confidence",
                       "classification_lock_at", "is_transfer", "tags", "notes")
_TRADE_TERM_TAGS = ("short", "long", "term_unknown")


def _norm_desc(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _reimport_key(date_s: str, amount, desc: str) -> tuple:
    try:
        amt = str(Decimal(str(amount)).quantize(Decimal("0.01")))
    except Exception:  # noqa: BLE001
        amt = str(amount)
    return (str(date_s), amt, _norm_desc(desc))


def _statement_tie(account_id: str, period: str) -> bool | None:
    """True/False when the stored opening + transactions = closing (cent tolerance),
    with the same coverage as ``find_breaks``; None when the statement is not covered."""
    from ledger_agent.core.database import get_conn

    with get_conn() as conn:
        snap = conn.execute(
            "SELECT s.beginning_balance, s.ending_balance, a.account_type"
            " FROM account_snapshots s JOIN accounts a ON a.id = s.account_id"
            " WHERE s.account_id=? AND s.statement_period=?", (account_id, period)).fetchone()
        # same coverage as scripts/tieout_report.find_breaks
        if (snap is None or snap[0] is None or snap[1] is None
                or snap[2] not in ("checking", "savings")):
            return None
        amts = [r[0] for r in conn.execute(
            "SELECT amount FROM transactions WHERE account_id=? AND statement_period=?",
            (account_id, period))]
    try:
        diff = Decimal(str(snap[0])) + sum((Decimal(str(a)) for a in amts), Decimal("0")) \
            - Decimal(str(snap[1]))
    except Exception:  # noqa: BLE001
        return None
    return abs(diff) <= Decimal("0.01")


def _reimport_one(stmt, pdf_name: str) -> dict:
    """Replace one stored statement (DB selected by ``FI_DB_PATH``).  Counts only."""
    from ledger_agent.core.database import (
        AccountRepo,
        ImportRegistry,
        PositionRepo,
        SnapshotRepo,
        TransactionRepo,
        get_conn,
    )

    out = {"status": "ok", "removed": 0, "added": 0, "codes_restored": 0,
           "unmatched_old": 0, "unmatched_new": 0, "tieout_after": None, "entity": None,
           "year": None, "codes_restored_fallback": 0, "lost_specific": 0,
           "tieout_before": None, "trade_terms_refreshed": 0,
           "parser": str(stmt.parser_id or "unknown"),
           "period": str(stmt.statement_period or "unknown")}
    acct = AccountRepo.find(stmt.institution, stmt.account_number_masked or "****")
    period = stmt.statement_period
    if acct is None or not ImportRegistry.already_imported(acct.id, period):
        out["status"] = "not_imported"
        return out
    out["entity"] = acct.entity_id
    out["year"] = int(str(period)[:4]) if str(period)[:4].isdigit() else None

    out["tieout_before"] = _statement_tie(acct.id, period)
    cols = ", ".join(("date", "description", "amount") + _REIMPORT_KEEP_COLS)
    with get_conn() as conn:
        old_rows = conn.execute(
            f"SELECT {cols} FROM transactions WHERE account_id=? AND statement_period=?",
            (acct.id, period)).fetchall()
        conn.execute("DELETE FROM transactions WHERE account_id=? AND statement_period=?",
                     (acct.id, period))
        conn.execute("DELETE FROM account_snapshots WHERE account_id=? AND statement_period=?",
                     (acct.id, period))
        conn.execute("DELETE FROM imported_statements WHERE account_id=? AND statement_period=?",
                     (acct.id, period))
    out["removed"] = len(old_rows)

    for t in stmt.transactions:
        t.account_id = acct.id
    TransactionRepo.bulk_insert(stmt.transactions)
    to_classify = [t for t in stmt.transactions if not t.coa_code]
    if to_classify:
        from ledger_agent.core.intelligence.classifier import classify_batch
        classify_batch(to_classify)
    if stmt.positions:
        for p in stmt.positions:
            p.account_id = acct.id
        PositionRepo.upsert_period(stmt.positions)
    if stmt.snapshot:
        stmt.snapshot.account_id = acct.id
        SnapshotRepo.upsert(stmt.snapshot)
    ImportRegistry.record(pdf_name, stmt.parser_id, acct.id, period)

    # Keep human work: pass 1 pairs old and new rows on (date, amount, normalised
    # description); pass 2 pairs the leftovers on (date, amount) when unique on both sides.
    pool: dict = {}
    for r in old_rows:
        pool.setdefault(_reimport_key(r["date"], r["amount"], r["description"]), []).append(r)
    review = ("", *_REVIEW_CODES)
    counts = {"exact": 0, "fallback": 0}
    with get_conn() as conn:
        new_rows = conn.execute(
            "SELECT id, date, description, amount, coa_code, tags FROM transactions"
            " WHERE account_id=? AND statement_period=? ORDER BY id", (acct.id, period)
        ).fetchall()

        def _apply(old, n, kind):
            old_code = old["coa_code"] or ""
            new_code = n["coa_code"] or ""
            new_tags = json.loads(n["tags"] or "[]")
            # C-26: the parser owns a realised trade's code and term unless a person locked it
            if "realised" in new_tags and not old["classification_lock_at"]:
                old_tags = json.loads(old["tags"] or "[]")
                tags = new_tags + [t for t in old_tags
                                   if t not in new_tags and t not in _TRADE_TERM_TAGS]
                conn.execute(
                    "UPDATE transactions SET tags=?, notes=?, is_transfer=? WHERE id=?",
                    (json.dumps(tags), old["notes"], old["is_transfer"], n["id"]))
                if old_code != new_code or (set(old_tags) ^ set(new_tags)) & set(_TRADE_TERM_TAGS):
                    out["trade_terms_refreshed"] += 1
                return
            # never demote: an old review/empty code never overwrites a new specific one
            if old_code and (old_code not in review or new_code in review):
                if old_code != new_code:
                    counts[kind] += 1
                sets = ", ".join(f"{c}=?" for c in _REIMPORT_KEEP_COLS)
                conn.execute(f"UPDATE transactions SET {sets} WHERE id=?",
                             (*[old[c] for c in _REIMPORT_KEEP_COLS], n["id"]))
            elif old["notes"]:
                conn.execute("UPDATE transactions SET notes=? WHERE id=?",
                             (old["notes"], n["id"]))

        left_new = []
        for n in new_rows:
            bucket = pool.get(_reimport_key(n["date"], n["amount"], n["description"]))
            if bucket:
                _apply(bucket.pop(0), n, "exact")
            else:
                left_new.append(n)
        left_old = [r for v in pool.values() for r in v]
        by_old: dict = {}
        for r in left_old:
            by_old.setdefault(_reimport_key(r["date"], r["amount"], "")[:2], []).append(r)
        by_new: dict = {}
        for n in left_new:
            by_new.setdefault(_reimport_key(n["date"], n["amount"], "")[:2], []).append(n)
        paired_old: set = set()
        paired_new = 0
        for k, olds in by_old.items():
            news = by_new.get(k, [])
            if len(olds) == 1 and len(news) == 1:
                _apply(olds[0], news[0], "fallback")
                paired_old.add(id(olds[0]))
                paired_new += 1
    rest_old = [r for r in left_old if id(r) not in paired_old]
    out["codes_restored"] = counts["exact"]
    out["codes_restored_fallback"] = counts["fallback"]
    out["unmatched_new"] = len(left_new) - paired_new
    out["unmatched_old"] = len(rest_old)
    out["lost_specific"] = sum(
        1 for r in rest_old
        if (r["coa_code"] and r["coa_code"] not in review) or r["classification_lock_at"])
    out["added"] = len(new_rows)
    out["tieout_after"] = _statement_tie(acct.id, period)
    return out


def reimport_statements(
    paths,
    *,
    dry_run: bool = True,
    db_path: Path | None = None,
    backup_dir: Path | None = None,
) -> dict:
    """R-15: replace the stored parse of already-imported statements.

    ``import_statements`` skips any (account, period) already imported, so parser fixes
    never reach stored rows.  For each named PDF (files, or folders searched for PDFs)
    this finds its (account, period) row, deletes that statement's transactions,
    snapshot and registry row, imports it fresh, then restores ``coa_code`` and its
    classifier meta onto new rows that match on (date, amount, normalised description)
    (never demoting a specific code to review/empty).  PDFs whose statement was never
    imported are reported ``not_imported`` and left alone (use the normal import).
    Everything is parsed before anything is written.

    Dry run (default) works on a throw-away copy of the DB; the real file is only read.
    ``dry_run=False`` first copies the DB to ``backup_dir`` (default ``data/backups``) and
    on any failure restores the DB from that backup.  Classifier memory is a temporary
    copy and only the local rule backend runs.  Returns counts, words and booleans only.
    """
    import shutil
    import tempfile

    import ledger_agent.core.parsers  # noqa: F401 - trigger auto-discovery
    from ledger_agent.core.config import DATA_DIR
    from ledger_agent.core.database import _resolve_db_path
    from ledger_agent.core.intelligence import ai_backend
    from ledger_agent.core.intelligence import memory as mem_mod
    from ledger_agent.core.intelligence.ai_backend.local_backend import LocalBackend
    from ledger_agent.core.parsers.base import BaseStatementParser
    from ledger_agent.core.parsers.registry import ParserRegistry

    real = _resolve_db_path(db_path)
    if not real.is_file():
        raise FileNotFoundError("database file not found")
    pdfs: list[Path] = []
    for p in paths:
        p = Path(p).expanduser()
        pdfs.extend(sorted(p.rglob("*.pdf")) if p.is_dir() else [p])

    parsed: list[tuple[str, object | None, str]] = []  # (file name, statement, failure)
    for pdf in pdfs:
        try:
            cls = ParserRegistry.detect(BaseStatementParser.extract_text(pdf))
            if cls is None:
                parsed.append((pdf.name, None, "no_parser"))
            else:
                parsed.append((pdf.name, cls().parse(pdf), ""))
        except Exception:  # noqa: BLE001
            parsed.append((pdf.name, None, "parse_error"))

    prev_env = os.environ.get("FI_DB_PATH")
    prev_mem, prev_backend = mem_mod._memory, ai_backend._instance
    backup: Path | None = None
    results: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="r15_reimport_") as tmp:
        try:
            if not dry_run:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                backup = (backup_dir or (DATA_DIR / "backups")) / f"{real.stem}-pre-r15-{stamp}.db"
                _sqlite_copy(real, backup)
                work = real
            else:
                work = Path(tmp) / "dryrun.db"
                _sqlite_copy(real, work)
            mem_file = Path(tmp) / "classification_memory.json"
            if Path(mem_mod.MEMORY_FILE).is_file():
                shutil.copy2(mem_mod.MEMORY_FILE, mem_file)
            mem_mod._memory = mem_mod.ClassificationMemory(mem_file)
            ai_backend._instance = LocalBackend()
            os.environ["FI_DB_PATH"] = str(work)
            from ledger_agent.core.database import init_db
            init_db()
            try:
                years: dict[str, set[int]] = {}
                for name, stmt, failure in parsed:
                    if stmt is None:
                        results.append({"status": failure, "removed": 0, "added": 0,
                                        "codes_restored": 0, "unmatched_old": 0,
                                        "unmatched_new": 0, "tieout_after": None,
                                        "tieout_before": None, "lost_specific": 0,
                                        "codes_restored_fallback": 0,
                                        "trade_terms_refreshed": 0,
                                        "parser": "unknown", "period": "unknown"})
                        continue
                    res = _reimport_one(stmt, name)
                    if res["status"] == "ok" and res["entity"] and res["year"]:
                        years.setdefault(res["entity"], set()).add(res["year"])
                    results.append(res)
                if years:
                    post_import(sorted(years), years)
                from ledger_agent.core.database import get_conn
                with get_conn() as conn:
                    term_unknown_after = conn.execute(
                        "SELECT COUNT(*) FROM transactions WHERE tags LIKE ?",
                        ('%"term_unknown"%',)).fetchone()[0]
            except Exception:
                if backup is not None:
                    _sqlite_copy(backup, real)
                raise
        finally:
            mem_mod._memory, ai_backend._instance = prev_mem, prev_backend
            if prev_env is None:
                os.environ.pop("FI_DB_PATH", None)
            else:
                os.environ["FI_DB_PATH"] = prev_env
    keys = ("removed", "added", "codes_restored", "codes_restored_fallback",
            "unmatched_old", "unmatched_new", "lost_specific", "trade_terms_refreshed")
    return {
        "applied": not dry_run,
        "statements": [{k: r[k] for k in ("status", "parser", "period", "tieout_before",
                                          "tieout_after", *keys)} for r in results],
        "totals": {k: sum(r[k] for r in results) for k in keys},
        "backup_created": bool(backup and backup.is_file()),
        "backup_path": str(backup) if backup else None,
        "trade_term_unknown_after": term_unknown_after,
    }
