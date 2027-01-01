"""M-08: banking words in other languages are not names; names still are."""
from __future__ import annotations

import pytest

from ledger_agent.core.privacy import redact


@pytest.mark.parametrize("text", [
    "KONTOFÜHRUNGSGEBÜHR", "GEHALTSZAHLUNG", "LOHNZAHLUNG", "MIETZAHLUNG BÜRO",
    "STEUERZAHLUNG", "ÜBERWEISUNGSGEBÜHR", "BANKGEBÜHR", "KREDITKARTENGEBÜHREN",
    "COMISION BANCARIA", "FRAIS BANCAIRES", "LOYER BUREAU", "ALUGUEL ESCRITORIO",
    "TARIFA BANCÁRIA",
])
def test_banking_words_stay_readable(text):
    assert redact(text, scope="openai")[0] == text


@pytest.mark.parametrize("text, name", [
    ("GEHALT JÜRGEN MÜLLER", "MÜLLER"),
    ("ZAHLUNG AN JÜRGEN MÜLLER", "JÜRGEN"),
    ("MIETZAHLUNG STEINBANK", "STEINBANK"),        # only partly made of known words
    ("LOHNZAHLUNG KONTOWSKI", "KONTOWSKI"),
    ("PAGO OFICINA QUILLONA", "QUILLONA"),
    ("STEUERMANN BÜROBEDARF", "STEUERMANN"),
])
def test_names_are_still_masked(text, name):
    assert name not in redact(text, scope="openai")[0]
