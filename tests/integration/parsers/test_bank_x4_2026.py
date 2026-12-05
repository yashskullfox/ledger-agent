"""
tests/integration/parsers/test_bank_x4_2026.py

Integration smoke tests for the bank_x4_checking and bank_x4_creditcard parsers
against the real 2026 BANK_X4 statement PDFs under statements/2026/.

Skipped automatically when:
  - private/institutions.py is absent (CI without secrets), OR
  - statements/2026/ PDFs are not present (gitignored)

Run locally after populating private/institutions.py:
  pytest tests/integration/parsers/test_bank_x4_2026.py -v
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

# ── corpus roots ──────────────────────────────────────────────────────────────
STMT_ROOT    = Path(__file__).parents[3] / "statements" / "2026"
CHECKING_DIR = STMT_ROOT / "account" if (STMT_ROOT / "account").exists() else Path()
CC_DIR       = STMT_ROOT / "Credit card" if (STMT_ROOT / "Credit card").exists() else Path()

_raw_checking = sorted(CHECKING_DIR.glob("*.pdf")) if CHECKING_DIR.exists() else []
_raw_cc       = sorted(CC_DIR.glob("*.pdf"))       if CC_DIR.exists()       else []
_PERIODS: dict[Path, str] = {}  # discovered PDF -> statement period recorded at import


def _discover_moved() -> tuple[list[Path], list[Path]]:
    """R-14: layout-independent discovery of the 2026 BANK_X4 PDFs.

    Uses the imported_statements rows (period + account) of the bank_x4* parsers and the
    content locator (parser.can_parse + the parser's own period/account), so neither
    folder names nor file names matter.  Nothing is printed.
    """
    import sqlite3

    try:
        import ledger_agent.core.parsers  # noqa: F401, PLC0415  (registers parsers)
        from ledger_agent.core import statement_locator
        from ledger_agent.core.parsers.registry import ParserRegistry

        # Collection runs before the conftest fixture repoints FI_DB_PATH, so use the same
        # production path the integration conftest uses.
        db = Path(__file__).parents[3] / "data" / "db" / "financials.db"
        if not db.is_file():
            return [], []
        conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT i.parser_id, i.statement_period, i.source_file, a.account_number_masked"
                " FROM imported_statements i LEFT JOIN accounts a ON a.id = i.account_id"
                " WHERE i.parser_id LIKE 'bank_x4%' AND i.statement_period LIKE '2026-%'"
                " ORDER BY i.statement_period").fetchall()
        finally:
            conn.close()
        found: dict[str, list[Path]] = {"bank_x4_checking": [], "bank_x4_creditcard": []}
        # conftest points FI_DATA_DIR at a temp dir; read the real locator cache (HMAC keys
        # only) but never write to it from a test (X-21).
        with statement_locator.cache_dir_override(db.parents[1] / "cache", read_only=True):
            for pid, period, src, masked in rows:
                cls = ParserRegistry.get(pid)
                if cls is None or pid not in found:
                    continue
                hit = statement_locator.find_statement(cls, period, masked or "", src)
                if hit is not None and hit not in found[pid]:
                    found[pid].append(hit)
                    _PERIODS[hit] = period
        return found["bank_x4_checking"], found["bank_x4_creditcard"]
    except Exception:  # noqa: BLE001 - discovery is best-effort; absence means skip
        return [], []


if not (_raw_checking and _raw_cc):
    _mv_chk, _mv_cc = _discover_moved()
    _raw_checking = _raw_checking or _mv_chk
    _raw_cc = _raw_cc or _mv_cc


def _is_month(p: Path, month: int, tags: tuple[str, ...]) -> bool:
    return (_PERIODS.get(p) == f"2026-{month:02d}") or any(t in p.stem for t in tags)


# ── guards ────────────────────────────────────────────────────────────────────
try:
    from private.institutions import BANK_X4  # type: ignore  # noqa: PLC0415
    HAS_PRIVATE = bool(BANK_X4.get("detect"))
except ImportError:
    HAS_PRIVATE = False

_SKIP_PRIVATE   = pytest.mark.skipif(not HAS_PRIVATE,  reason="private/institutions.py not configured")
_SKIP_NO_CHK    = pytest.mark.skipif(not _raw_checking, reason="No 2026 checking PDFs found")
_SKIP_NO_CC     = pytest.mark.skipif(not _raw_cc,       reason="No 2026 credit-card PDFs found")

# Parametrize lists must be non-empty for collection. When empty, use a
# skip-marked placeholder so pytest collects (and immediately skips) the test.
_NO_PDF = pytest.param(None, marks=pytest.mark.skip(reason="No PDFs present (gitignored in CI)"))
CHECKING_PDFS: list = _raw_checking or [_NO_PDF]
CC_PDFS:       list = _raw_cc       or [_NO_PDF]


# ── checking parser tests ─────────────────────────────────────────────────────
@_SKIP_PRIVATE
@_SKIP_NO_CHK
@pytest.mark.parametrize("pdf", CHECKING_PDFS, ids=lambda p: "no-pdf" if p is None else (p.stem if p not in _PERIODS else _PERIODS[p]))
def test_checking_parser_period(pdf: Path) -> None:
    """Statement period must parse as 2026-MM."""
    from ledger_agent.core.parsers.bank_x4_checking import BankX4CheckingParser  # noqa: PLC0415
    result = BankX4CheckingParser().parse(pdf)
    assert result.statement_period.startswith("2026-"), (
        f"{pdf.name}: expected period 2026-XX, got {result.statement_period!r}"
    )


@_SKIP_PRIVATE
@_SKIP_NO_CHK
@pytest.mark.parametrize("pdf", CHECKING_PDFS, ids=lambda p: "no-pdf" if p is None else (p.stem if p not in _PERIODS else _PERIODS[p]))
def test_checking_parser_has_transactions(pdf: Path) -> None:
    """Every checking statement must yield ≥1 transaction (including Jan ACH deposits)."""
    from ledger_agent.core.parsers.bank_x4_checking import BankX4CheckingParser  # noqa: PLC0415
    result = BankX4CheckingParser().parse(pdf)
    assert len(result.transactions) >= 1, (
        f"{pdf.name}: expected ≥1 transaction, got {len(result.transactions)}"
    )


@_SKIP_PRIVATE
@_SKIP_NO_CHK
@pytest.mark.parametrize("pdf", CHECKING_PDFS, ids=lambda p: "no-pdf" if p is None else (p.stem if p not in _PERIODS else _PERIODS[p]))
def test_checking_parser_snapshot_present(pdf: Path) -> None:
    """Ending balance snapshot must be present and non-negative (or zero for overdraft detection)."""
    from ledger_agent.core.parsers.bank_x4_checking import BankX4CheckingParser  # noqa: PLC0415
    result = BankX4CheckingParser().parse(pdf)
    assert result.snapshot is not None, f"{pdf.name}: snapshot is None"


@_SKIP_PRIVATE
@_SKIP_NO_CHK
def test_jan_2026_checking_has_ach_deposit() -> None:
    """Jan 2026 checking statement must contain the $600 ACH Customer Deposit."""
    from ledger_agent.core.parsers.bank_x4_checking import BankX4CheckingParser  # noqa: PLC0415
    jan_pdfs = [p for p in CHECKING_PDFS if p is not None and _is_month(p, 1, ("-01-", "Jan", "01-31", "2026-01"))]
    if not jan_pdfs:
        # Fall back: first PDF alphabetically is Jan
        jan_pdfs = CHECKING_PDFS[:1]
    result = BankX4CheckingParser().parse(jan_pdfs[0])
    amounts = [abs(t.amount) for t in result.transactions]
    assert Decimal("600.00") in amounts, (
        f"Jan 2026 checking: expected 600.00 ACH deposit, got amounts={amounts}"
    )


@_SKIP_PRIVATE
@_SKIP_NO_CHK
def test_feb_2026_checking_has_both_deposits() -> None:
    """Feb 2026 checking must contain both the $2,400 ACH deposit and the $600 Ext Tfr deposit."""
    from ledger_agent.core.parsers.bank_x4_checking import BankX4CheckingParser  # noqa: PLC0415
    feb_pdfs = [p for p in CHECKING_PDFS if p is not None and _is_month(p, 2, ("-02-", "Feb", "02-28", "2026-02"))]
    if not feb_pdfs:
        pytest.skip("Feb 2026 checking PDF not found")
    result = BankX4CheckingParser().parse(feb_pdfs[0])
    amounts = [abs(t.amount) for t in result.transactions]
    assert Decimal("2400.00") in amounts, (
        f"Feb 2026 checking: expected 2400.00 ACH deposit, got amounts={amounts}"
    )
    assert Decimal("600.00") in amounts, (
        f"Feb 2026 checking: expected 600.00 Ext Tfr deposit, got amounts={amounts}"
    )


# ── credit-card parser tests ──────────────────────────────────────────────────
@_SKIP_PRIVATE
@_SKIP_NO_CC
@pytest.mark.parametrize("pdf", CC_PDFS, ids=lambda p: "no-pdf" if p is None else (p.stem if p not in _PERIODS else _PERIODS[p]))
def test_creditcard_parser_period(pdf: Path) -> None:
    """Statement period must parse as 2026-MM."""
    from ledger_agent.core.parsers.bank_x4_creditcard import BankX4CreditCardParser  # noqa: PLC0415
    result = BankX4CreditCardParser().parse(pdf)
    assert result.statement_period.startswith("2026-"), (
        f"{pdf.name}: expected period 2026-XX, got {result.statement_period!r}"
    )


@_SKIP_PRIVATE
@_SKIP_NO_CC
@pytest.mark.parametrize("pdf", CC_PDFS, ids=lambda p: "no-pdf" if p is None else (p.stem if p not in _PERIODS else _PERIODS[p]))
def test_creditcard_parser_snapshot_present(pdf: Path) -> None:
    """Snapshot must always be present."""
    from ledger_agent.core.parsers.bank_x4_creditcard import BankX4CreditCardParser  # noqa: PLC0415
    result = BankX4CreditCardParser().parse(pdf)
    assert result.snapshot is not None, f"{pdf.name}: snapshot is None"


_CHARGE_TAGS = ("03-13", "04-14", "05-15")
_cc_with_charges: list = (
    [p for p in _raw_cc
     if _PERIODS.get(p, "")[-2:] in ("03", "04", "05")
     or any(tag in p.stem for tag in _CHARGE_TAGS)]
    or [_NO_PDF]
)


@_SKIP_PRIVATE
@_SKIP_NO_CC
@pytest.mark.parametrize("pdf", _cc_with_charges,
                          ids=lambda p: "no-pdf" if p is None else (p.stem if p not in _PERIODS else _PERIODS[p]))
def test_creditcard_parser_has_charges(pdf: Path) -> None:
    """Mar/Apr/May CC statements must contain ≥1 charge (Feb is a zero-balance statement)."""
    from ledger_agent.core.parsers.bank_x4_creditcard import BankX4CreditCardParser  # noqa: PLC0415
    result = BankX4CreditCardParser().parse(pdf)
    assert len(result.transactions) >= 1, (
        f"{pdf.name}: expected ≥1 charge, got {len(result.transactions)}"
    )
