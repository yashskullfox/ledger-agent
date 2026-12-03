"""
ledger_agent.core.config  –  Canonical configuration for ledger_agent
─────────────────────────────────────────────────────────────────────
All tuneable constants are loaded from environment variables.
Never hard-code secrets, API keys, or personal data in this file.

This is the canonical home for runtime configuration. The top-level
`config.py` at the repo root is a thin compatibility shim that re-exports
the symbols defined here (see that file for migration context).

Environment variables (prefix: FI_):
  FI_DB_PATH                Override SQLite database path
  FI_DATA_DIR               Override data directory
  FI_AUTO_CLASSIFY_THRESHOLD      Fuzzy match threshold (0-100, default 85)
  FI_LOCAL_CONFIDENCE_THRESHOLD   Chain escalation threshold (0.0-1.0, default 0.65)
  FI_LOG_LEVEL              Logging level: DEBUG/INFO/WARNING/ERROR (default INFO)
  FI_LOG_FORMAT             Logging format: json/rich/plain (default rich)
  FI_AI_BACKEND             AI backend: local/openai/gemini/anthropic/openai_compatible/ollama
                            (default local; unknown values warn and use local)
  FI_OPENAI_API_KEY         OpenAI API key (required if FI_AI_BACKEND=openai;
                            optional for openai_compatible/ollama)
  FI_OPENAI_BASE_URL        OpenAI-compatible endpoint URL (optional for openai;
                            ollama default http://localhost:11434/v1)
  FI_GEMINI_API_KEY         Gemini API key (required if FI_AI_BACKEND=gemini)
  FI_ANTHROPIC_API_KEY      Anthropic API key (required if FI_AI_BACKEND=anthropic;
                            ANTHROPIC_API_KEY is accepted as a fallback;
                            ANTHROPIC_AUTH_TOKEN is accepted as a bearer token
                            when no API key is set)
  FI_OPENAI_MODEL           OpenAI model (default gpt-4o-mini; llama3.1 for
                            openai_compatible/ollama)
  FI_GEMINI_MODEL           Gemini model (default gemini-1.5-flash)
  FI_ANTHROPIC_MODEL        Anthropic model (default claude-haiku-5-5)
  FI_ANTHROPIC_EFFORT       Anthropic output_config.effort (default low; none = omit)
  FI_MEMORY_FILE            Override classification memory JSON path
  FI_DEFAULT_ENTITY_NAME    Pre-fill entity name in setup wizard
  FI_DEFAULT_ENTITY_STATE   Pre-fill entity state in setup wizard
  FI_STATE_TAX_RATE         Entity-level state PTET rate (default 0.05)
  FI_STATEMENTS_DIR         Override default statements folder (data/statements/)
  FI_STATEMENT_GLOB         Glob pattern for statement files (default *.pdf)
  FI_AI_EGRESS_MODE         PII firewall: redact|strict|mock|passthrough (default redact)
  FI_AI_EGRESS_MODE_ACK     Required for passthrough: I_understand_the_risk
  FI_PRIVACY_ENTITY_NAME    Legal entity name to redact as <ENTITY_NAME> in AI payloads
  FI_PRIVACY_NER            Enable spaCy NER: spacy (optional, default off)
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# ── Helpers ───────────────────────────────────────────────────────────────────


def _env_str(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key, "")
    try:
        return int(raw)
    except (ValueError, TypeError):
        return default


def _env_float(key: str, default: float) -> float:
    raw = os.environ.get(key, "")
    try:
        return float(raw)
    except (ValueError, TypeError):
        return default


def _env_path(key: str, default: Path) -> Path:
    raw = os.environ.get(key, "")
    return Path(raw) if raw.strip() else default


def _assert_no_hardcoded_secrets() -> None:
    """
    Scan this file at import time for common secret patterns.
    Raises RuntimeError if any are found (catches accidental commits).
    """
    _bad_patterns = [
        r"sk-[A-Za-z0-9]{20,}",  # OpenAI key
        r"AIza[A-Za-z0-9_\-]{35}",  # Google/Gemini key
        r"xoxb-[A-Za-z0-9\-]{50,}",  # Slack bot token
        r"ghp_[A-Za-z0-9]{36,}",  # GitHub PAT
        r"(?i)password\s*=\s*['\"][^'\"]{6,}",  # hardcoded password
    ]
    src = Path(__file__).read_text(encoding="utf-8")
    for pat in _bad_patterns:
        if re.search(pat, src):
            raise RuntimeError(
                f"[config.py] Hardcoded secret detected (pattern: {pat!r}). "
                "Use environment variables instead."
            )


_assert_no_hardcoded_secrets()

# ── Root paths ────────────────────────────────────────────────────────────────
# ROOT_DIR resolves to the repository root (two levels up from this file:
# <repo>/ledger_agent/core/config.py → <repo>/).
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = _env_path("FI_DATA_DIR", ROOT_DIR / "data")
STATEMENTS_DIR = _env_path("FI_STATEMENTS_DIR", DATA_DIR / "statements")
DB_DIR = DATA_DIR / "db"
EXPORTS_DIR = DATA_DIR / "exports"

# Glob pattern for statement discovery (R-45)
STATEMENT_GLOB = _env_str("FI_STATEMENT_GLOB", "*.pdf")

for _d in (STATEMENTS_DIR, DB_DIR, EXPORTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ── Database ──────────────────────────────────────────────────────────────────
DB_PATH = _env_path("FI_DB_PATH", DB_DIR / "financials.db")

# ── Entity defaults (editable via first-run wizard) ──────────────────────────
DEFAULT_ENTITY_NAME = _env_str("FI_DEFAULT_ENTITY_NAME", "")
DEFAULT_ENTITY_TYPE = _env_str("FI_DEFAULT_ENTITY_TYPE", "LLC")
DEFAULT_ENTITY_STATE = _env_str("FI_DEFAULT_ENTITY_STATE", "")

# ── Accounting settings ───────────────────────────────────────────────────────
DEFAULT_CURRENCY = "USD"
FISCAL_YEAR_START_MM = _env_int("FI_FISCAL_YEAR_START_MM", 1)

# ── Parser confidence thresholds ─────────────────────────────────────────────
AUTO_CLASSIFY_THRESHOLD = _env_int("FI_AUTO_CLASSIFY_THRESHOLD", 85)

# Minimum local-backend confidence before the chain escalates to remote AI.
# Range 0.0–1.0.  Higher = fewer API calls (more local-only).  Default: 0.65.
LOCAL_CONFIDENCE_THRESHOLD: float = _env_float("FI_LOCAL_CONFIDENCE_THRESHOLD", 0.65)

# ── Intelligence / memory ────────────────────────────────────────────────────
MEMORY_FILE = _env_path("FI_MEMORY_FILE", DB_DIR / "classification_memory.json")

# ── AI Backend ────────────────────────────────────────────────────────────────
# local | openai | gemini | anthropic | openai_compatible | ollama
# (registry + unknown-value handling: ledger_agent/core/intelligence/ai_backend/__init__.py)
AI_BACKEND = _env_str("FI_AI_BACKEND", "local").lower()

# Backends that speak the OpenAI protocol to a self-hosted / third-party endpoint.
OPENAI_COMPATIBLE_BACKENDS = frozenset({"openai_compatible", "ollama"})
OLLAMA_DEFAULT_BASE_URL = "http://localhost:11434/v1"

OPENAI_BASE_URL = _env_str("FI_OPENAI_BASE_URL", "")
OPENAI_MODEL = _env_str(
    "FI_OPENAI_MODEL",
    "llama3.1" if AI_BACKEND in OPENAI_COMPATIBLE_BACKENDS else "gpt-4o-mini",
)
GEMINI_MODEL = _env_str("FI_GEMINI_MODEL", "gemini-1.5-flash")
ANTHROPIC_MODEL = _env_str("FI_ANTHROPIC_MODEL", "claude-haiku-5-5")
ANTHROPIC_EFFORT = _env_str("FI_ANTHROPIC_EFFORT", "low").lower()

# Env var(s) holding the API key for each remote backend (first non-empty wins).
_AI_KEY_VARS: dict[str, tuple[str, ...]] = {
    "openai": ("FI_OPENAI_API_KEY",),
    "gemini": ("FI_GEMINI_API_KEY",),
    "anthropic": ("FI_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
    "openai_compatible": ("FI_OPENAI_API_KEY",),
    "ollama": ("FI_OPENAI_API_KEY",),
}


def _first_env(*keys: str) -> str | None:
    for key in keys:
        val = _env_str(key)
        if val:
            return val
    return None


def anthropic_api_key() -> str | None:
    """FI_ANTHROPIC_API_KEY, else ANTHROPIC_API_KEY, else None."""
    return _first_env("FI_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY")


def anthropic_auth_token() -> str | None:
    """ANTHROPIC_AUTH_TOKEN (bearer credential), else None."""
    return _first_env("ANTHROPIC_AUTH_TOKEN")


def openai_compatible_api_key() -> str | None:
    """Optional key for an OpenAI-compatible endpoint (None → placeholder is sent)."""
    return _first_env(*_AI_KEY_VARS["openai_compatible"])


def ai_api_key(backend: str | None = None) -> str | None:
    """Return the API key for ``backend`` (default: the configured one), or None."""
    name = (backend or AI_BACKEND).lower()
    keys = _AI_KEY_VARS.get(name)
    return _first_env(*keys) if keys else None


def validate_ai_config(backend: str | None = None) -> None:
    """
    Raise ValueError if ``backend`` (default: FI_AI_BACKEND) is missing a
    required API key.  openai_compatible / ollama never require a key.
    """
    name = (backend or AI_BACKEND).lower()
    if name in OPENAI_COMPATIBLE_BACKENDS or name not in _AI_KEY_VARS:
        return
    # Zero-arg call for the configured backend keeps ai_api_key() patchable.
    key = ai_api_key() if name == AI_BACKEND else ai_api_key(name)
    if not key:
        var = " or ".join(_AI_KEY_VARS[name])
        raise ValueError(
            f"FI_AI_BACKEND={name!r} requires {var} to be set. "
            "Add it to your .env file (never commit .env to version control)."
        )


# ── Logging ───────────────────────────────────────────────────────────────────
LOG_LEVEL = _env_str("FI_LOG_LEVEL", "INFO").upper()
LOG_FORMAT = _env_str("FI_LOG_FORMAT", "rich").lower()  # rich | json | plain

# ── Report settings ───────────────────────────────────────────────────────────
REPORT_DATE_FMT = "%B %d, %Y"
REPORT_PERIOD_FMT = "%Y-%m"

# ── Supported statement parsers (human-readable labels) ─────────────────────
# This dict is informational (used for UI display and validation messages).
# The authoritative registration lives in each parser module via
# ParserRegistry.register(), auto-loaded by parsers/__init__.py.
# Keys mirror the pseudonymised PARSER_ID values declared in each
# ledger_agent/core/parsers/*.py module.
KNOWN_PARSERS = {
    "bank_x_checking": "BANK_X Simple Business Checking",
    "bank_x2_checking": "BANK_X2 Business Checking",
    "bank_x3_checking": "BANK_X3 Business Checking",
    "bank_x4_checking": "BANK_X4 Business Checking",
    "bank_x4_creditcard": "BANK_X4 Business Credit Card",
    "broker_y_brokerage": "BROKER_Y Brokerage / Investment Account",
    "broker_z": "BROKER_Z Activity Statement",
}

# ── Chart-of-Accounts account-type labels ────────────────────────────────────
ACCOUNT_TYPE_LABELS = {
    "asset": "Assets",
    "liability": "Liabilities",
    "equity": "Members' Equity",
    "revenue": "Revenue",
    "expense": "Expenses",
}

# ── Privacy / Egress Control (R-46) ──────────────────────────────────────────
# redact     – apply PII tokenisation (default, recommended)
# strict     – redact + post-sweep that fails if any digit-run ≥ 7 remains
# mock       – short-circuit: never call remote; return stub classification
# passthrough – no redaction; requires FI_AI_EGRESS_MODE_ACK=I_understand_the_risk
AI_EGRESS_MODE = _env_str("FI_AI_EGRESS_MODE", "redact").lower()
AI_EGRESS_MODE_ACK = _env_str("FI_AI_EGRESS_MODE_ACK", "")

# Legal entity name to token-replace as <ENTITY_NAME> in all outbound AI payloads.
# Set to your LLC / business name so it never leaves the machine in the clear.
PRIVACY_ENTITY_NAME = _env_str("FI_PRIVACY_ENTITY_NAME", "")

# Optional: set to 'spacy' to activate spaCy NER for higher-quality person detection.
# Requires: pip install spacy && python -m spacy download en_core_web_sm
PRIVACY_NER = _env_str("FI_PRIVACY_NER", "").lower()

# ── Disclaimers ───────────────────────────────────────────────────────────────
NOT_TAX_ADVICE_DISCLAIMER = (
    "Not tax advice. Generated by ledger-agent for informational purposes only. "
    "Consult a licensed CPA or tax professional before filing."
)

