"""
cli/quick_scan.py  –  Quick Scan mode
────────────────────────────────────────────────────────────────────
One command to go from a folder of PDFs to a full balance sheet
plus tax obligations.

Usage:
    python main.py scan [FOLDER_PATH]
    ./run.sh scan ~/Documents/statements/2025-01/

What it does:
  1. Discovers all PDF files in FOLDER_PATH (recursively optional)
  2. Auto-detects the correct parser for each PDF
  3. Imports any new statements (skips duplicates unless --force)
  4. Runs interactive multiple-choice classification for unclassified txns
  5. Displays the balance sheet for all imported periods
  6. Displays the fiscal year's PTET estimate (api.pte_estimate, basis-labelled)
  7. Offers to export context JSON for AI/GitHub consumption
  8. Offers to save exports (CSV / Excel / JSON)
"""
from __future__ import annotations

from pathlib import Path

from ledger_agent.core.logging_setup import get_logger

log = get_logger(__name__)


def cmd_quick_scan(folder: str | None = None, force: bool = False) -> None:
    """
    Auto-import all PDFs from a folder, then generate balance sheet + tax report.

    Args:
        folder: Path to folder containing PDF statements. Prompts if None.
        force:  Re-import even if statement was already imported.
    """
    from ledger_agent.cli.prompts import (
        ask_select,
        ask_text,
        print_error,
        print_info,
        print_warning,
        prompt_classify,
    )
    from ledger_agent.core.config import STATEMENTS_DIR
    from ledger_agent.core.database import SnapshotRepo, init_db

    init_db()

    try:
        from rich.console import Console
        from rich.panel import Panel
        Console().print(Panel(
            "[bold green]⚡ Quick Scan Mode[/bold green]\n"
            "[dim]Auto-import all PDFs → Balance Sheet + Tax Estimate[/dim]",
            border_style="green",
        ))
    except ImportError:
        print("\n=== Quick Scan Mode ===\n")

    from ledger_agent.cli.commands import _get_or_setup_entity
    entity = _get_or_setup_entity()
    if not entity:
        print_error("No entity configured.")
        return

    if not folder:
        folder = ask_text(
            "Path to folder containing PDF statements:",
            default=str(STATEMENTS_DIR),
        )
    scan_dir = Path(folder).expanduser().resolve()
    if not scan_dir.is_dir():
        print_error(f"Directory not found: {scan_dir}")
        return

    pdf_files = sorted(scan_dir.rglob("*.pdf")) + sorted(scan_dir.rglob("*.PDF"))
    if not pdf_files:
        print_warning(f"No PDF files found in: {scan_dir}")
        return

    print_info(f"Found {len(pdf_files)} PDF file(s) in {scan_dir}")

    _load_all_parsers()

    from ledger_agent.core.exceptions import ParserNotFoundError

    imported_count = 0
    skipped_count = 0
    failed: list[str] = []
    # C-12: entities whose accounts received rows in this scan (transfer-candidate pass).
    touched_entities: set[str] = set()
    # C-15: fiscal years touched per entity (partner-withholding reclass).
    touched_years: dict[str, set[int]] = {}

    for pdf_path in pdf_files:
        print_info(f"\n📄 Processing: [bold]{pdf_path.name}[/bold]")
        try:
            touched = _import_single(
                pdf_path=pdf_path,
                entity=entity,
                force=force,
                prompt_classify_fn=prompt_classify,
            )
            if touched:
                touched_entities.add(touched[0])
                if touched[1]:
                    touched_years.setdefault(touched[0], set()).add(touched[1])
            imported_count += 1
        except _AlreadyImportedSkip:
            print_warning(f"  ⏭  Already imported – skipping ({pdf_path.name})")
            skipped_count += 1
        except ParserNotFoundError as exc:
            print_warning(f"  ⚠  No parser: {exc}")
            failed.append(pdf_path.name)
        except Exception as exc:
            log.exception("Import failed", extra={"file": str(pdf_path)})
            print_error(f"  ✗  Failed: {exc}")
            failed.append(pdf_path.name)

    print_info(
        f"\n✅ Imported: {imported_count}  |  "
        f"⏭ Skipped: {skipped_count}  |  "
        f"❌ Failed: {len(failed)}"
    )
    if failed:
        print_warning("Failed files: " + ", ".join(failed))

    # C-15: partner-withholding reclass once per touched entity and year, after all
    # classification and before the transfer pass (same order as import_statements).
    from ledger_agent.cli.commands import _reclassify_withholding
    for entity_id in sorted(touched_years):
        for year in sorted(touched_years[entity_id]):
            _reclassify_withholding(entity_id, year)

    # C-12: after every statement is in (both legs of a transfer may sit in different
    # PDFs), run the C-03 transfer-candidate pass once per affected entity.
    # Best-effort, as in api.import_statements.
    for entity_id in sorted(touched_entities):
        try:
            from ledger_agent.core import api
            n_confirmed = api.confirm_transfer_candidates(entity_id)
            if n_confirmed:
                print_info(f"Confirmed {n_confirmed} internal transfer leg(s).")
        except Exception as xfer_exc:
            log.warning("Transfer-candidate confirmation skipped: %s", xfer_exc)

    if imported_count == 0 and skipped_count == 0:
        print_error("No statements processed. Aborting report generation.")
        return

    snapshots = SnapshotRepo.list_for_entity(entity.id)
    periods = sorted({s.statement_period for s in snapshots}, reverse=True)
    if not periods:
        print_warning("No data available for reporting.")
        return

    all_label = f"All periods ({', '.join(periods)})"
    period_choice = ask_select(
        "Generate report for:",
        choices=[periods[0], all_label] + [p for p in periods[1:]],
        default=periods[0],
    )
    report_periods = periods if all_label in period_choice else [period_choice]

    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder
    from ledger_agent.core.reports.renderer import render_balance_sheet

    for p in report_periods:
        bs = BalanceSheetBuilder(entity.id, p).build()
        render_balance_sheet(bs)

    # Tax: the fiscal year's api.pte_estimate (card Q-02) — once per year shown,
    # never a single month projected ×12.
    for year in sorted({int(p[:4]) for p in report_periods}):
        _show_tax_estimate(year)

    if len(report_periods) > 1:
        from ledger_agent.cli.commands import cmd_mom_summary
        cmd_mom_summary()

    _offer_exports(entity, report_periods[-1], periods)


class _AlreadyImportedSkip(Exception):
    pass


def _load_all_parsers() -> None:
    """Import parsers package — auto-discovery in parsers/__init__.py handles everything."""
    import ledger_agent.core.parsers  # noqa: F401


def _import_single(
    pdf_path: Path, entity, force: bool, prompt_classify_fn
) -> tuple[str, int | None] | None:
    """Import one PDF. Raises _AlreadyImportedSkip or ParserNotFoundError.

    Returns ``(entity id owning the account that received transactions, statement
    fiscal year)`` (C-12 / C-15), or ``None`` when the statement had none.
    """
    from ledger_agent.cli.commands import _default_account_name, _infer_account_type
    from ledger_agent.core.database import (
        AccountRepo,
        ImportRegistry,
        PositionRepo,
        SnapshotRepo,
        TransactionRepo,
    )
    from ledger_agent.core.intelligence.classifier import classify_batch
    from ledger_agent.core.models import Account
    from ledger_agent.core.parsers.base import BaseStatementParser
    from ledger_agent.core.parsers.registry import ParserRegistry

    raw_text = BaseStatementParser.extract_text(pdf_path)
    parser_cls = ParserRegistry.detect_or_raise(raw_text)

    parser = parser_cls()
    stmt = parser.parse(pdf_path)

    acct = AccountRepo.find(stmt.institution, stmt.account_number_masked)
    if acct is None:
        acct = Account(
            entity_id=entity.id,
            name=_default_account_name(stmt.statement_type),
            institution=stmt.institution,
            account_type=_infer_account_type(stmt.statement_type),
            account_number_masked=stmt.account_number_masked,
        )
        AccountRepo.upsert(acct)

    # Check duplicate
    if ImportRegistry.already_imported(acct.id, stmt.statement_period) and not force:
        raise _AlreadyImportedSkip()

    # Persist
    for t in stmt.transactions:
        t.account_id = acct.id
    TransactionRepo.bulk_insert(stmt.transactions)

    if stmt.positions:
        for p in stmt.positions:
            p.account_id = acct.id
        PositionRepo.upsert_period(stmt.positions)

    if stmt.snapshot:
        stmt.snapshot.account_id = acct.id
        SnapshotRepo.upsert(stmt.snapshot)

    # Classify
    unclassified = [t for t in stmt.transactions if not t.coa_code]
    if unclassified:
        from ledger_agent.cli.prompts import print_info
        print_info(f"  → Classifying {len(unclassified)} transactions…")
        _, auto, prompted = classify_batch(unclassified, prompt_fn=prompt_classify_fn)
        print_info(f"  → {auto} auto-classified, {prompted} prompted.")

    # Register
    ImportRegistry.record(str(pdf_path), stmt.parser_id, acct.id, stmt.statement_period)
    from ledger_agent.cli.prompts import print_success
    print_success(
        f"  ✓ {stmt.institution} | {stmt.statement_period} | "
        f"{len(stmt.transactions)} txns | ${stmt.snapshot.ending_balance:,.2f}"
        if stmt.snapshot else
        f"  ✓ {stmt.institution} | {stmt.statement_period} | {len(stmt.transactions)} txns"
    )
    if not stmt.transactions:
        return None
    from ledger_agent.cli.commands import _statement_year
    return acct.entity_id, _statement_year(stmt)


def _show_tax_estimate(year: int) -> None:
    """Print the fiscal year's PTET estimate from ``api.pte_estimate`` (basis-labelled)."""
    try:
        from ledger_agent.core import api
        from ledger_agent.core.reports.renderer import render_pte_estimate
        try:
            est = api.pte_estimate(year)
        except ValueError as exc:
            from ledger_agent.cli.prompts import print_info
            print_info(f"No tax estimate for FY{year}: {exc}")
            return
        render_pte_estimate(est)
    except Exception as exc:
        log.warning("Tax estimate failed", extra={"error": str(exc)})


def _offer_exports(entity, latest_period: str, all_periods: list[str]) -> None:
    """Offer export options after the scan."""
    from ledger_agent.cli.prompts import ask_select, print_info, print_success
    from ledger_agent.core.accounting.balance_sheet import BalanceSheetBuilder

    export = ask_select(
        "Export options:",
        choices=[
            "CSV",
            "Excel (.xlsx)",
            "JSON",
            "AI Context JSON (for Claude / GPT / Perplexity)",
            "No thanks",
        ],
        default="No thanks",
    )

    if export == "No thanks":
        return

    bs = BalanceSheetBuilder(entity.id, latest_period).build()

    if export == "CSV":
        from ledger_agent.core.reports.renderer import export_balance_sheet_csv
        path = export_balance_sheet_csv(bs)
        print_success(f"Saved: {path}")

    elif export == "Excel (.xlsx)":
        from ledger_agent.core.reports.renderer import export_balance_sheet_excel
        path = export_balance_sheet_excel(bs)
        if path:
            print_success(f"Saved: {path}")

    elif export == "JSON":
        from ledger_agent.core.reports.renderer import export_balance_sheet_json
        path = export_balance_sheet_json(bs)
        print_success(f"Saved: {path}")

    elif "AI Context" in export:
        from adapters.context_builder import build_context, save_context
        from ledger_agent.core.config import EXPORTS_DIR
        ctx_path = EXPORTS_DIR / f"ai_context_{latest_period}.json"
        ctx = build_context(entity.id, latest_period)
        save_context(ctx, ctx_path)
        print_success(f"AI context saved: {ctx_path}")
        print_info(
            "[dim]Pass this file to any AI assistant for financial Q&A:\n"
            "  'Here is my financial data: [paste content] – please analyze it.'[/dim]"
        )
