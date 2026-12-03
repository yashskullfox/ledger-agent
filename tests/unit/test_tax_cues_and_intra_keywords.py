"""M-07 Spanish tax-payment routing and C-09 private-keyword / fuzzy / suggestion fixes.

Synthetic data only; the private intra-transfer keywords are replaced by monkeypatch.
"""
from __future__ import annotations

import pytest

from ledger_agent.core.intelligence.ai_backend import local_backend as lb
from ledger_agent.core.intelligence.rules.loader import keyword_pattern, matches_keyword


@pytest.fixture
def backend():
    return lb.LocalBackend()


# ── M-07 ───────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("memo,code", [
    ("PAGO IMPUESTOS FEDERALES IRS 941", "5040"),          # payroll deposit -> entity expense
    ("DEPOSITO NÓMINA IRS EFTPS", "5040"),
    ("PAGO ESTIMADO IMPUESTO FEDERAL SOCIO_1", "3040"),    # partner estimate -> draw
    ("IRS 1040ES PAGO ESTIMADO", "3040"),
    ("PAGO IMPUESTO ESTIMADO", "3040"),
    ("PAGO PTET HACIENDA ESTATAL", "5045"),                # elected state PTET
    ("PTE IMPUESTO ESTATAL", "5045"),
    ("PAGO IMPUESTOS FEDERALES ENTITY_A", "9999"),         # federal, no cue -> review
    ("IRS USATAXPYMT 941 1040ES", "9999"),                 # conflicting cues -> review
])
def test_spanish_tax_routes(backend, memo, code):
    r = backend.classify_transaction(memo, -250.0)
    assert r["coa_code"] == code, r


def test_spanish_tax_routes_outflows_only(backend):
    assert backend.classify_transaction("PAGO ESTIMADO IMPUESTO FEDERAL", 250.0)["coa_code"] != "3040"


def test_spanish_plain_state_tax_still_generic_rule(backend):
    # Same as English "STATE TAX": no D3 cue, so the generic state-tax rule applies.
    assert backend.classify_transaction("IMPUESTO ESTATAL", -50.0)["coa_code"] == "5055"
    assert backend.classify_transaction("STATE TAX", -50.0)["coa_code"] == "5055"


def test_locale_restriction_disables_spanish_cues(monkeypatch):
    monkeypatch.setenv("FI_CLASSIFIER_LOCALES", "en")
    from ledger_agent.core.intelligence.rules.loader import route_tax_payment

    assert route_tax_payment("PAGO ESTIMADO IMPUESTO FEDERAL") is None
    assert route_tax_payment("IRS 1040ES ESTIMATED").code == "3040"


@pytest.mark.parametrize("memo", [
    "ACH USATAXPYMT IRS 941 ENTITY_A", "IRS EST TAX PARTNER_2", "ACH USATAXPYMT IRS ENTITY_A",
    "EFTPS TAX PAYMENT", "IRS 941 1040ES", "ACH DEBIT MO-PTE DEPT OF REVENUE",
    "STATE DOR PTE PAYMENT", "PTET ESTIMATE", "FIRST AFFAIRS CHAIRS", "STATE TAX PAYMENT",
    "QUARTERLY TAX PAYMENT", "ESTIMATED PAYMENT STATE TAX", "GitHub subscription",
])
def test_locale_router_matches_english_withholding_router(memo):
    from ledger_agent.core.accounting.withholding import classify_tax_payment
    from ledger_agent.core.intelligence.rules.loader import route_tax_payment

    assert route_tax_payment(memo) == classify_tax_payment(memo)


# ── C-09 item 1: dead IRS fuzzy path ───────────────────────────────────────────
def test_irs_exact_word_still_routes(backend):
    assert backend.classify_transaction("IRS", -10.0)["coa_code"] == "9999"
    r = backend.classify_transaction("IRS", 10.0)
    assert r["coa_code"] == "3040"


def test_irs_typo_no_longer_fuzzy_5050(backend):
    assert backend.classify_transaction("IRSS", -10.0)["coa_code"] != "5050"


# ── C-09 item 2: private intra keywords are whole-word ─────────────────────────
def test_keyword_pattern_boundaries():
    p = keyword_pattern("ACMEPAY")
    assert p.search("xfer ACMEPAY 1234") and p.search("ACMEPAY*REF99") and p.search("acmepay")
    assert not p.search("ACMEPAYROLL") and not p.search("SUPERACMEPAY")
    assert matches_keyword("ACME  PAY", ["acme pay"])
    assert not matches_keyword("anything", ["", "  "])


def test_backend_intra_keywords_whole_word(monkeypatch, backend):
    monkeypatch.setattr(
        lb, "_INTRA_XFER_RULES",
        [(keyword_pattern("ZQXBANK"), "9000", "Inter-Account Transfer", True)],
    )
    assert backend.classify_transaction("ZQXBANK 1234 SWEEP", -5.0)["coa_code"] == "9000"
    assert backend.classify_transaction("ZQXBANKS DEPOSIT", -5.0)["coa_code"] != "9000"


def test_bank_x_parser_keywords_whole_word(monkeypatch):
    from ledger_agent.core.parsers import bank_x_checking as bx

    monkeypatch.setitem(bx._CFG, "intra_xfer_keywords", ["ZQXBANK"])
    assert bx._transfer_flags("ZQXBANK 99 SWEEP") == (True, True)
    assert bx._transfer_flags("ZQXBANKING SERVICES") != (True, True)


# ── C-09 item 3: suggestion helper passes COA context ─────────────────────────
def test_suggest_classification_passes_context(monkeypatch):
    from ledger_agent.core.intelligence import classifier

    seen = {}

    class FakeBackend:
        backend_name = "fake"

        def classify_transaction(self, description, amount, context=None):
            seen["context"] = context
            return {"coa_code": "5010", "coa_name": "Software", "confidence": 0.9}

    monkeypatch.setattr(
        "ledger_agent.core.intelligence.ai_backend.get_backend", lambda *a, **k: FakeBackend()
    )
    monkeypatch.setattr(classifier, "get_memory", lambda: type("M", (), {
        "lookup": staticmethod(lambda *a, **k: None)})())
    monkeypatch.setattr(classifier.COARepo, "list_all", staticmethod(lambda: ["E1"]))
    classifier.suggest_classification("SOME VENDOR", -5.0)
    assert seen["context"] == {"coa_entries": ["E1"]}


# ── C-19: bank_x2/x3/x4 whole-word intra-transfer keywords ────────────────────
def _internal_callables():
    import inspect

    from ledger_agent.core.parsers import bank_x2_checking as b2
    from ledger_agent.core.parsers import bank_x3_checking as b3
    from ledger_agent.core.parsers import bank_x4_checking as b4

    out = []
    for mod in (b2, b3):
        cls = next(c for _, c in inspect.getmembers(mod, inspect.isclass)
                   if "_is_internal" in vars(c))
        out.append((mod, cls._is_internal))
    out.append((b4, b4._is_internal))
    return out


@pytest.mark.parametrize("idx", [0, 1, 2])
def test_x2_x3_x4_keywords_whole_word(monkeypatch, idx):
    mod, fn = _internal_callables()[idx]
    monkeypatch.setitem(mod._CFG, "intra_xfer_keywords", ["ZQXBANK", "ZQX  OWN"])
    assert fn("ZQXBANK 99 SWEEP")
    assert not fn("ZQXBANKING SERVICES")
    assert fn("pay ZQX    OWN acct")
