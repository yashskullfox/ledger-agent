from __future__ import annotations

import dataclasses
import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any

from ledger_agent.core.config import NOT_TAX_ADVICE_DISCLAIMER

log = logging.getLogger(__name__)

# Q-01: accepted values of the optional ``basis`` argument of ``pte_estimate``
# (mirrors ``api.pte_estimate``).
PTE_BASIS_VALUES = ("auto", "full_year")


def _serialise(obj: Any) -> Any:
    import enum
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _serialise(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, list):
        return [_serialise(i) for i in obj]
    if isinstance(obj, dict):
        return {k: _serialise(v) for k, v in obj.items()}
    if hasattr(obj, "__dict__") and not callable(obj):
        return {k: _serialise(v) for k, v in obj.__dict__.items()}
    return obj


def _sanitise_pii_fields(data: Any) -> Any:
    """Replace known structural PII fields with opaque tokens before egress.

    Acts as a first-pass layer over the regex-based R-46 firewall.
    Covers fields that the regex engine cannot reliably catch because
    their values do not follow a detectable pattern (e.g. masked EINs
    containing asterisks, or proper names without a preceding keyword).
    """
    if isinstance(data, dict):
        out: dict = {}
        for k, v in data.items():
            if k in ("entity_name", "ein", "ein_masked") and isinstance(v, str) and v:
                out[k] = "<ENTITY>"
            elif k == "partner_name" and isinstance(v, str) and v:
                out[k] = "<PARTNER>"
            else:
                out[k] = _sanitise_pii_fields(v)
        return out
    if isinstance(data, list):
        return [_sanitise_pii_fields(i) for i in data]
    return data


def _ok(data: Any, *, allow_pii: bool = False) -> str:
    serialised = _serialise(data)
    if not allow_pii:
        serialised = _sanitise_pii_fields(serialised)
    if isinstance(serialised, dict):
        serialised["disclaimer"] = NOT_TAX_ADVICE_DISCLAIMER
    return json.dumps(serialised, indent=2, default=str)


TOOL_SCHEMAS: list[dict] = [
    {
        "name": "import_statements",
        "description": (
            "Scan a folder for PDF bank/brokerage statements, parse them, and persist "
            "all transactions into the ledger database.  Idempotent — re-importing the "
            "same file is a no-op.  Returns counts of imported, skipped, and failed files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Absolute or home-relative path to the statements folder.",
                },
                "allow_partial": {
                    "type": "boolean",
                    "description": (
                        "Reserved; currently has no effect (imports never refuse). "
                        "The completeness gate applies to generate_form_1065 / "
                        "generate_k1.  Default: false."
                    ),
                    "default": False,
                },
            },
            "required": ["folder"],
        },
    },
    {
        "name": "generate_balance_sheet",
        "description": (
            "Build a GAAP-style balance sheet for the last available period in the "
            "given fiscal year.  Returns total assets, liabilities, members equity, "
            "net income, and a full line-item breakdown.  Not tax advice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fiscal_year": {
                    "type": "integer",
                    "description": "Four-digit fiscal year (e.g. 2024).",
                },
            },
            "required": ["fiscal_year"],
        },
    },
    {
        "name": "generate_form_1065",
        "description": (
            "Produce Form 1065 partnership return data for the given fiscal year. "
            "Aggregates ordinary business income/loss and Schedule K items "
            "(capital gains, dividends, interest).  Not a substitute for a "
            "professionally prepared return.  Not tax advice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fiscal_year": {
                    "type": "integer",
                    "description": "Four-digit fiscal year (e.g. 2024).",
                },
                "allow_partial": {
                    "type": "boolean",
                    "description": (
                        "If true, compute provisional figures for a year with missing "
                        "statements instead of refusing.  Default: false."
                    ),
                    "default": False,
                },
            },
            "required": ["fiscal_year"],
        },
    },
    {
        "name": "generate_k1",
        "description": (
            "Generate Schedule K-1 for a single partner. "
            "Partner IDs are canonical slugs configured on the entity (see api.PARTNERS). "
            "Returns the partner's distributive share of income, gains, and deductions.  "
            "Not tax advice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fiscal_year": {
                    "type": "integer",
                    "description": "Four-digit fiscal year (e.g. 2024).",
                },
                "partner_id": {
                    "type": "string",
                    "description": "Canonical partner identifier slug (see api.PARTNERS keys).",
                    "enum": ["partner_1", "partner_2"],
                },
                "allow_partial": {
                    "type": "boolean",
                    "description": (
                        "If true, compute provisional figures for a year with missing "
                        "statements instead of refusing.  Default: false."
                    ),
                    "default": False,
                },
            },
            "required": ["fiscal_year", "partner_id"],
        },
    },
    {
        "name": "pte_estimate",
        "description": (
            "Compute quarterly estimated tax payments for the pass-through entity "
            "for the given fiscal year.  Returns net income, total annual tax, "
            "effective rate, and a quarterly payment schedule with due dates.  "
            "The result states its period basis (basis, through_period, "
            "months_covered, missing_statements).  Not tax advice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fiscal_year": {
                    "type": "integer",
                    "description": "Four-digit fiscal year (e.g. 2024).",
                },
                "basis": {
                    "type": "string",
                    "enum": list(PTE_BASIS_VALUES),
                    "default": "auto",
                    "description": (
                        "'auto' (default): full-year figures when all 12 months have "
                        "statements, otherwise income through the last fully-documented "
                        "quarter, annualized.  'full_year': every imported month, no "
                        "annualizing."
                    ),
                },
            },
            "required": ["fiscal_year"],
        },
    },
    {
        "name": "customer_summary",
        "description": (
            "Return a concise customer-readable outcome summary for the fiscal year. "
            "Includes profit/loss status, balance-sheet health, PTE due signal, "
            "confidence flags, and next actions. "
            "Follows the W27 CustomerSummary contract (docs/customer-summary-contract.md). "
            "Always check confidence_flags — any NOT_CLOSE_READY_* flag means the answer "
            "is directional only, not CPA-ready.  Not tax advice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fiscal_year": {
                    "type": "integer",
                    "description": "Four-digit fiscal year (e.g. 2026).",
                },
            },
            "required": ["fiscal_year"],
        },
    },
    {
        "name": "audit_year",
        "description": (
            "Run the CPA-style self-audit of the fiscal year's figures: statement "
            "tie-out, month-to-month account continuity, period coverage, unclassified "
            "and unknown COA codes, internal-transfer matching, owner-draw candidates, "
            "K-1 to Form 1065 allocation, and balance-sheet vs Form 1065 income. "
            "Returns an overall status (pass / warn / fail) and per-check status, "
            "summary and details (accounts referenced by opaque id and type only).  "
            "Not tax advice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fiscal_year": {
                    "type": "integer",
                    "description": "Four-digit fiscal year (e.g. 2026).",
                },
            },
            "required": ["fiscal_year"],
        },
    },
    {
        "name": "reconcile_year",
        "description": (
            "Run inter-account transfer reconciliation for the fiscal year. "
            "Matches INTRA_BANK_XFER / Zelle / wire transfers between accounts "
            "and flags unmatched movements.  Returns matched/unmatched counts "
            "and a list of issues.  Not tax advice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fiscal_year": {
                    "type": "integer",
                    "description": "Four-digit fiscal year (e.g. 2024).",
                },
            },
            "required": ["fiscal_year"],
        },
    },
]


def call_tool(name: str, arguments: dict, *, allow_pii: bool = False) -> str:
    import ledger_agent.core.api as api

    if name == "import_statements":
        folder = Path(arguments["folder"]).expanduser().resolve()
        allow_partial = bool(arguments.get("allow_partial", False))
        result = api.import_statements(folder, allow_partial=allow_partial)
        return _ok(result, allow_pii=allow_pii)

    if name == "generate_balance_sheet":
        year = int(arguments["fiscal_year"])
        bs = api.generate_balance_sheet(year)
        return _ok(bs, allow_pii=allow_pii)

    if name == "generate_form_1065":
        year = int(arguments["fiscal_year"])
        allow_partial = bool(arguments.get("allow_partial", False))
        try:
            f = api.generate_form_1065(year, allow_partial=allow_partial)
        except api.IncompleteYearError:
            raise ValueError(api.INCOMPLETE_YEAR_MESSAGE) from None  # fixed text, client-safe
        return _ok(f, allow_pii=allow_pii)

    if name == "generate_k1":
        year = int(arguments["fiscal_year"])
        partner = str(arguments["partner_id"])
        allow_partial = bool(arguments.get("allow_partial", False))
        try:
            k1 = api.generate_k1(year, partner, allow_partial=allow_partial)
        except api.IncompleteYearError:
            raise ValueError(api.INCOMPLETE_YEAR_MESSAGE) from None  # fixed text, client-safe
        return _ok(k1, allow_pii=allow_pii)

    if name == "pte_estimate":
        year = int(arguments["fiscal_year"])
        basis = arguments.get("basis")
        if basis is None:
            basis = "auto"
        if not isinstance(basis, str) or basis not in PTE_BASIS_VALUES:
            # Fixed message: never echo the caller's value.
            raise ValueError("basis must be 'auto' or 'full_year'")
        est = api.pte_estimate(year, basis=basis)
        return _ok(est, allow_pii=allow_pii)

    if name == "customer_summary":
        year = int(arguments["fiscal_year"])
        summary = api.build_customer_summary(year)
        return _ok(summary, allow_pii=allow_pii)

    if name == "audit_year":
        year = int(arguments["fiscal_year"])
        return _ok(api.audit_year(year), allow_pii=allow_pii)

    if name == "reconcile_year":
        year = int(arguments["fiscal_year"])
        r = api.reconcile_year(year)
        return _ok(r, allow_pii=allow_pii)

    raise ValueError(f"Unknown tool: {name!r}")
