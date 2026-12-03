"""M-01: per-locale local rules, accent folding, locale selection, escalation switch."""
from __future__ import annotations

import pytest

from ledger_agent.core.config import LOCAL_CONFIDENCE_THRESHOLD
from ledger_agent.core.intelligence.ai_backend.base import AIBackend
from ledger_agent.core.intelligence.ai_backend.chained_backend import ChainedBackend
from ledger_agent.core.intelligence.ai_backend.local_backend import LocalBackend
from ledger_agent.core.intelligence.rules import loader

ES_CASES = [
    ("PAGO DE NÓMINA ENERO", -5000.0, "5021"),
    ("Pago nomina enero", -5000.0, "5021"),
    ("ALQUILER OFICINA MARZO", -1200.0, "5080"),
    ("COMISIÓN BANCARIA MENSUAL", -15.0, "5020"),
    ("Impuesto estatal trimestral", -800.0, "5055"),
]

EN_DESCRIPTIONS = [
    ("ADP PAYROLL 1234", -100.0), ("PAYROLL TAX", -50.0), ("GOOGLE*FI", -10.0),
    ("AWS DRAWS", -5.0), ("UPS GROUPS", -5.0), ("THEIRS", -5.0), ("TAXIDERMY", -5.0),
    ("MONTHLY FEE", -5.0), ("DIVIDEND", 20.0), ("INTUIT35986178", -9.0),
    ("RENT PAYMENT", -900.0), ("SALARY", -100.0), ("RANDOM MERCHANT", -3.0),
    ("DEPOSIT", 100.0), ("LAW OFFICE", -100.0), ("NOTARY", -10.0), ("ALQUILER", 5.0),
    ("STATE TAX", -3.0), ("TRANSFER TO CREDIT CARD", -3.0), ("SUBSCRIPTION", -3.0),
    ("AMAZON.COM*AB12", -3.0), ("ABOGADO", -1.0), ("INTEREST EARNED", 1.0),
]


@pytest.mark.parametrize("desc,amount,code", ES_CASES)
def test_spanish_classified_locally_above_threshold(monkeypatch, desc, amount, code):
    monkeypatch.delenv("FI_CLASSIFIER_LOCALES", raising=False)
    r = LocalBackend().classify_transaction(desc, amount)
    assert r["coa_code"] == code
    assert r["confidence"] >= LOCAL_CONFIDENCE_THRESHOLD


def test_accent_and_plain_both_hit(monkeypatch):
    monkeypatch.delenv("FI_CLASSIFIER_LOCALES", raising=False)
    a = LocalBackend().classify_transaction("nómina", -1.0)
    b = LocalBackend().classify_transaction("nomina", -1.0)
    assert a["coa_code"] == b["coa_code"] == "5021"


def test_locale_restriction(monkeypatch):
    monkeypatch.setenv("FI_CLASSIFIER_LOCALES", "en")
    r = LocalBackend().classify_transaction("PAGO DE NÓMINA ENERO", -5000.0)
    assert r["confidence"] < LOCAL_CONFIDENCE_THRESHOLD
    monkeypatch.setenv("FI_CLASSIFIER_LOCALES", "es, EN")
    assert loader.active_locales() == ["en", "es"]


def test_es_does_not_change_english_results(monkeypatch):
    monkeypatch.setenv("FI_CLASSIFIER_LOCALES", "en")
    base = [LocalBackend().classify_transaction(d, a) for d, a in EN_DESCRIPTIONS]
    monkeypatch.delenv("FI_CLASSIFIER_LOCALES")
    both = [LocalBackend().classify_transaction(d, a) for d, a in EN_DESCRIPTIONS]
    for (d, _), x, y in zip(EN_DESCRIPTIONS, base, both, strict=True):
        # "ALQUILER" / "ABOGADO" are Spanish words by design; all others must be identical.
        if d in ("ALQUILER", "ABOGADO"):
            continue
        assert x == y, d


def test_rule_files_ship_as_package_resources():
    assert {"en", "es"} <= set(loader.shipped_locales())
    assert loader.load_rules()


class _Remote(AIBackend):
    def __init__(self):
        self.calls = 0

    @property
    def backend_name(self):
        return "fake"

    def classify_transaction(self, description, amount, context=None):
        self.calls += 1
        return {"coa_code": "5080", "coa_name": "Other Operating Expenses",
                "is_transfer": False, "confidence": 0.9}

    def enhance_memory_rule(self, pattern, coa_code, confirmed_count):
        return {}

    def explain_classification(self, description, coa_code, coa_name):
        return ""

    def on_user_confirmed(self, description, coa_code, coa_name, is_transfer):
        return None


def test_escalate_unmatched_default_calls_remote(monkeypatch):
    monkeypatch.delenv("FI_AI_ESCALATE_UNMATCHED", raising=False)
    remote = _Remote()
    r = ChainedBackend(remote, threshold=0.65).classify_transaction("ZZQX NOVEL", -5.0)
    assert remote.calls == 1 and r["coa_code"] == "5080"


def test_escalate_unmatched_off_keeps_suspense(monkeypatch):
    monkeypatch.setenv("FI_AI_ESCALATE_UNMATCHED", "0")
    remote = _Remote()
    chain = ChainedBackend(remote, threshold=0.65)
    r = chain.classify_transaction("ZZQX NOVEL", -5.0)
    assert remote.calls == 0 and r["coa_code"] == "9999"
    # A locally matched row is unaffected.
    assert chain.classify_transaction("nomina", -5.0)["coa_code"] == "5021"
    assert remote.calls == 0
