"""P-19: number shapes that must not survive the egress firewall.  Synthetic data only."""
from __future__ import annotations

import random
import re

import pytest

from ledger_agent.core import config as _cfg
from ledger_agent.core import privacy
from ledger_agent.core.privacy import (
    PrivacyLeakError,
    audit_egress,
    contains_account_reference,
    redact,
    unredact,
)

SCOPES = [
    "openai", "openai_compatible", "gemini", "anthropic", "ollama", "ai_classification",
    "ai_context", "mcp_response", "memory_file", "log", "unlisted_scope",
]

# (text, digit parts that must disappear)
SHAPES = [
    ("pay 739-4815162 done", ["739", "4815162"]),
    ("pay 739 4815162 done", ["739", "4815162"]),
    ("pay 4815162 done", ["4815162"]),
    ("pay 48-15-16-2 done", ["48-15-16"]),
    ("pay 48 151 6234 done", ["151", "6234"]),
    ("pay 4815-162 done", ["4815", "162"]),
    ("pay 4815 1623-42 done", ["4815", "1623"]),
    ("2026 4815162 fee", ["4815162"]),
    ("REF 4815", ["4815"]),
    ("Ref:48151", ["48151"]),
    ("REFERENCE NO. 481516", ["481516"]),
    ("IND ID:4815", ["4815"]),
    ("TRACE# 48151", ["48151"]),
    ("TRACE NUMBER 4815", ["4815"]),
    ("CONF 4815", ["4815"]),
    ("Confirmation: 481516", ["481516"]),
    ("NO. 4815", ["4815"]),
    ("Check #4815", ["4815"]),
    ("web :#48151", ["48151"]),
    ("Referencia 4815", ["4815"]),
    ("Confirmación 4815", ["4815"]),
    ("Núm. 4815", ["4815"]),
    ("Referenz-Nr. 4815", ["4815"]),
    ("Beleg 48151", ["48151"]),
    ("Référence 4815", ["4815"]),
    ("Virement n° 4815", ["4815"]),
    ("REFERENCE NO. 4815 1623", ["4815", "1623"]),
    ("account ending in 4815 1623", ["4815", "1623"]),
]

NEGATIVES = [
    "Posted 2026-01-15 ok",
    "Posted 01/15/2026 ok",
    "Posted 01-15-2026 and 15 01 2026",
    "Period 2026-01-01 2026-01-31",
    "Period 2026-01 2026-02",
    "Period 20260101-20260131",
    "Statement 2026-0115 ok",
    "ts 2026-11-23T21:56:44.471290+00:00",
    "run 20260115103045 done",  # redaction: allow (synthetic)
    "Amount 12345678.90 debit",
    "Amount 12,345,678.00 debit",
    "Betrag 1 234 567,89 EUR",
    "Total $12345678 and € 1 234 567",
    "ID 4815.00 amount",
    "ID 2026-01-15",
    "Fiscal 2025-2026 and 2024 2025 2026",
    "Invoice 2026 1500",
    "Ref 2025",
    "Invoice 481516 paid",
    "PAID 4815 units 10-20",
    "id 4fde3df7-1881-4234-a567-b16d4bb3a612 ok",
    "sha 4fde3df71881234567b16d4bb3a6 ok",  # redaction: allow (synthetic)
    "Internal error (ref:1234567a)",
    "Internal error (ref:4815abcd)",
]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(_cfg, "AI_EGRESS_MODE", "redact")
    monkeypatch.setattr(_cfg, "PRIVACY_ENTITY_NAME", "")
    monkeypatch.delenv("FI_PRIVACY_ENTITY_NAME", raising=False)
    privacy._reset_session()
    yield
    privacy._reset_session()


def _bare(text: str) -> str:
    return re.sub(r"<[A-Z0-9]+_(?:\d{3}|\*\*\*)>", "", text)


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("text, parts", SHAPES, ids=[s[0] for s in SHAPES])
def test_shape_is_masked(scope, text, parts):
    out, mapping = redact(text, scope=scope)
    assert not any(p in _bare(out) for p in parts)
    assert contains_account_reference(out) is None
    assert unredact(out, mapping) == text


@pytest.mark.parametrize("text, parts", SHAPES, ids=[s[0] for s in SHAPES])
def test_gate_blocks_unmasked_shape(text, parts):
    for payload in (text, {"messages": [{"content": text}]}, {"content": "line\n" + text}):
        with pytest.raises(PrivacyLeakError):
            audit_egress(payload)
    audit_egress({"content": redact(text, scope="openai")[0]})


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("text", NEGATIVES)
def test_exclusions_are_kept(scope, text):
    out, _ = redact(text, scope=scope)
    assert "<ACCT_" not in out
    assert contains_account_reference(text) is None


def _random_number(rng: random.Random) -> tuple[str, list[str]]:
    """A random 7-18 digit number in a random grouping (first digit 3-8, so that
    no group looks like a year and the whole does not look like a date)."""
    while True:
        groups, left = [], rng.randint(7, 18)
        while left:
            size = min(left, rng.randint(1, 8))
            groups.append(str(rng.randint(3, 8))
                          + "".join(str(rng.randint(0, 9)) for _ in range(size - 1)))
            left -= size
        digits = "".join(groups)
        if len(digits) == 8 and privacy._is_date8(digits):
            continue
        if any(len(g) == 8 and privacy._is_date8(g) for g in groups):
            continue
        text = groups[0]
        style = rng.choice(["-", " ", "mixed"])
        for g in groups[1:]:
            text += (rng.choice("- ") if style == "mixed" else style) + g
        return text, groups


def test_random_account_numbers_leave_no_long_part():
    rng = random.Random(19)
    prefixes = ["", "Transfer to ", "REF ", "acct ", "x", "ID:", "#"]
    for _ in range(1500):
        number, groups = _random_number(rng)
        text = f"{rng.choice(prefixes)}{number} ok"
        out, _ = redact(text, scope=rng.choice(SCOPES))
        assert not any(len(g) >= 4 and g in _bare(out) for g in groups), "part survived"
        assert contains_account_reference(out) is None
        with pytest.raises(PrivacyLeakError):
            audit_egress({"content": text})
