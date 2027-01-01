"""M-04 real-SDK smoke test (OWNER-RUN, optional).

Owner command (real keys in the environment or .env; nothing else needed):

    ./run.sh python scripts/ai_provider_smoke.py
    .venv/bin/python scripts/ai_provider_smoke.py --providers openai,anthropic
    FI_OPENAI_MODEL=<model> .venv/bin/python scripts/ai_provider_smoke.py \
        --providers ollama --languages          # a model on this computer, no key

``--languages`` adds one synthetic row in each of several languages and compares the code
with the expected ones (``expected=True``); the exit code is 1 when fewer than 3 in 4 match.

For every provider (openai, gemini, anthropic) it classifies 3 SYNTHETIC
descriptions with the real SDK, with the egress mode forced to ``redact``.
A provider whose SDK or key is missing prints ``skipped (missing sdk/key)``.

stdout carries only: provider, item number, COA code, confidence, or the words
``fell back to local`` / ``error <ExceptionType>``.  Never descriptions beyond
the synthetic ones (not printed), amounts, or keys.  App logging is disabled.
"""
from __future__ import annotations

import argparse
import importlib
import logging
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

PROVIDERS = ("openai", "gemini", "anthropic")
LOCAL_PROVIDERS = ("ollama",)  # run only when asked for
_SDK_MODULE = {
    "openai": "openai",
    "ollama": "openai",
    "gemini": "google.generativeai",
    "anthropic": "anthropic",
}
SYNTHETIC = (
    ("SYNTHETIC MONTHLY SOFTWARE SUBSCRIPTION", -20.0),
    ("SYNTHETIC WIRE TRANSFER FEE", -15.0),
    ("SYNTHETIC STATIONERY ORDER", -42.0),
)
# language, description, amount, codes a bookkeeper would accept
LANGUAGES = (
    ("es", "SUSCRIPCION MENSUAL DE SOFTWARE", -20.0, {"5010"}),
    ("de", "KONTOFÜHRUNGSGEBÜHR", -15.0, {"5020"}),
    ("fr", "SALAIRE EMPLOYE MENSUEL", -2000.0, {"5021"}),
    ("pt", "TARIFA BANCÁRIA MENSAL", -9.0, {"5020"}),
    ("ja", "振込手数料", -3.0, {"5020"}),
    ("hi", "कार्यालय किराया भुगतान", -900.0, {"5080"}),
    ("zh", "办公用品采购", -60.0, {"5061"}),
    ("ru", "КОМИССИЯ БАНКА", -5.0, {"5020"}),
)


_STAND_IN_NAMES = {
    "FI_PRIVACY_ENTITY_NAME": "Zorvexa Haldenby Group",
    "FI_PARTNER_1_NAME": "Quillona Abernastic",
    "FI_PARTNER_2_NAME": "Tamsinel Verholtz",
}


def _sdk_present(provider: str) -> bool:
    try:
        importlib.import_module(_SDK_MODULE[provider])
    except Exception:  # ImportError, or a broken partial install
        return False
    return True


def _build(provider: str):
    """Return the bare remote backend (not chained: local rules must not mask failures)."""
    if provider == "openai":
        from ledger_agent.core.intelligence.ai_backend.openai_backend import OpenAIBackend
        return OpenAIBackend()
    if provider == "gemini":
        from ledger_agent.core.intelligence.ai_backend.gemini_backend import GeminiBackend
        return GeminiBackend()
    if provider == "ollama":
        from ledger_agent.core import config
        from ledger_agent.core.intelligence.ai_backend.openai_backend import (
            OpenAICompatibleBackend,
        )
        return OpenAICompatibleBackend(default_base_url=config.OLLAMA_DEFAULT_BASE_URL)
    from ledger_agent.core.intelligence.ai_backend.anthropic_backend import AnthropicBackend
    return AnthropicBackend()


def smoke_provider(provider: str, out, languages: bool = False) -> str:
    """Run the 3 synthetic classifications; returns a status word. Prints via ``out``."""
    from ledger_agent.core import config

    config.AI_EGRESS_MODE = "redact"  # belt and braces if config was imported earlier
    if not _sdk_present(provider) or not (
            provider in LOCAL_PROVIDERS or config.ai_api_key(provider)):
        print(f"{provider}: skipped (missing sdk/key)", file=out)
        return "skipped"
    try:
        backend = _build(provider)
    except Exception as exc:
        print(f"{provider}: error {type(exc).__name__}", file=out)
        return "error"

    fell_back: list[bool] = []

    class _Probe:
        """Stands in for the local fallback so a silent fallback is visible."""

        def classify_transaction(self, description, amount, context=None):
            fell_back.append(True)
            return {"coa_code": "-", "confidence": 0.0}

    backend._local = lambda: _Probe()  # instance override of the staticmethod
    status = "ok"
    rows = [(str(i), desc, amount, None) for i, (desc, amount) in enumerate(SYNTHETIC, 1)]
    if languages:
        rows += list(LANGUAGES)
    matched = 0
    for i, desc, amount, accepted in rows:
        fell_back.clear()
        try:
            res = backend.classify_transaction(desc, amount)
        except Exception as exc:
            print(f"{provider} #{i}: error {type(exc).__name__}", file=out)
            status = "error"
            continue
        if fell_back:
            print(f"{provider} #{i}: fell back to local (remote call failed)", file=out)
            status = "error"
            continue
        code = str(res.get("coa_code", "?"))
        try:
            conf = f"{float(res.get('confidence', 0.0)):.2f}"
        except (TypeError, ValueError):
            conf = "?"
        verdict = "" if accepted is None else f" expected={code in accepted}"
        matched += bool(accepted and code in accepted)
        print(f"{provider} #{i}: code={code} confidence={conf}{verdict}", file=out)
    if languages:
        print(f"{provider} languages: {matched} of {len(LANGUAGES)} as expected", file=out)
        if matched * 4 < len(LANGUAGES) * 3:
            status = "error"
    return status


def main(argv: list[str] | None = None, out=None) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--providers", default=",".join(PROVIDERS),
        help="comma-separated subset of: " + ",".join(PROVIDERS + LOCAL_PROVIDERS),
    )
    ap.add_argument("--languages", action="store_true",
                    help="also classify one synthetic row in each of several languages")
    args = ap.parse_args(argv)
    wanted = [p.strip() for p in args.providers.split(",") if p.strip()]
    unknown = [p for p in wanted if p not in PROVIDERS + LOCAL_PROVIDERS]
    if unknown:
        ap.error("unknown provider(s); choose from " + ",".join(PROVIDERS + LOCAL_PROVIDERS))
    prev_disable = logging.root.manager.disable
    # C-33: remote AI needs names to mask.  The texts here are synthetic, so stand-ins do
    # where the owner has not set the real ones yet.
    forced = {"FI_AI_EGRESS_MODE": "redact",
              **{k: v for k, v in _STAND_IN_NAMES.items() if not os.environ.get(k)}}
    previous = {k: os.environ.get(k) for k in forced}
    logging.disable(logging.CRITICAL)
    os.environ.update(forced)
    try:
        print("egress mode: redact (forced); 3 synthetic descriptions per provider", file=out)
        statuses = [smoke_provider(p, out, args.languages) for p in wanted]
    finally:
        logging.disable(prev_disable)
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return 1 if "error" in statuses else 0


if __name__ == "__main__":
    sys.exit(main())
