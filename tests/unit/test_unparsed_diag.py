"""R-19 unparsed-PDF diagnostic: synthetic parsers and monkeypatched extraction only."""
from __future__ import annotations

import importlib.util
import logging
import re
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_t_{name}", REPO / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ud = _load("unparsed_diag")
# goal_check disables logging at import; restore so later log tests are unaffected.
_LOG_LEVEL = logging.root.manager.disable
DIAG_LINE = _load("goal_check")._DIAG_LINE
logging.disable(_LOG_LEVEL)


def _fake_parser(monkeypatch, pid: str, tokens: list[str]) -> type:
    mod = types.ModuleType(f"_fake_{pid}")
    mod._CFG = {"detect": tokens}
    monkeypatch.setitem(sys.modules, mod.__name__, mod)

    def can_parse(cls, text):
        return all(t in text.upper() for t in tokens)

    return type(pid, (), {"__module__": mod.__name__, "can_parse": classmethod(can_parse)})


@pytest.fixture
def setup(monkeypatch, tmp_path):
    parsers = {
        "fake_broker": _fake_parser(monkeypatch, "fake_broker",
                                    ["SYNTHBROKER", "PORTFOLIO VALUE"]),
        "fake_other": _fake_parser(monkeypatch, "fake_other", ["SYNTHOTHER"]),
    }
    monkeypatch.setattr(ud, "_parsers", lambda: parsers)
    texts: dict[str, object] = {}

    def extract(path):
        value = texts[path.name]
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(ud, "_extract", extract)

    def add(name, value, pages=1):
        (tmp_path / name).write_bytes(b"")
        texts[name] = value if isinstance(value, Exception) else (value, pages, value)

    return tmp_path, add


def test_near_miss_broker_layout_no_leaks(setup):
    root, add = setup
    add("Secretname_4821.pdf",
        "SynthBroker LLC\nPortfolioValue\nAccount Summary\n"
        "Statement Period: February 1, 2026 - February 28, 2026\n"
        "Account Number: XXXX-4821\nSecretperson deposit 9,876.54\n", pages=3)
    add("claimed.pdf", "SYNTHOTHER statement")
    out = ud.diagnose(Path("unused.db"), 2026, (root,))
    assert out[0] == "FY2026 unparsed-diag: pdfs=2 claimed=1 unclaimed=1"
    assert ("pdf=1 pages=3 lines=6 text_extracted=True period_guess=2026-02 "
            "has_account_mask=True") in out
    assert "pdf=1 closest=fake_broker" in out
    assert "pdf=1 parser=fake_broker token_hits=1 of 2 nospace_hits=2" in out
    assert "pdf=1 parser=fake_other token_hits=0 of 1 nospace_hits=0" in out
    assert any(ln.startswith("pdf=1 header=") for ln in out)
    assert all(DIAG_LINE.fullmatch(ln) for ln in out)
    blob = "\n".join(out).lower()
    for leak in ("secret", "4821", "9,876", "876.54", "synthbroker", "portfolio", str(root)):
        assert leak.lower() not in blob
    assert not re.search(r"\.pdf", blob)


def test_image_only_and_unreadable_pdf(setup):
    root, add = setup
    add("a.pdf", "", pages=2)
    add("b.pdf", ValueError("secretmessage 1234"))
    out = ud.diagnose(Path("unused.db"), 2026, (root, root))
    assert out[0] == "FY2026 unparsed-diag: pdfs=2 claimed=0 unclaimed=2"
    assert ("pdf=1 pages=2 lines=0 text_extracted=False period_guess=none "
            "has_account_mask=False") in out
    assert "pdf=1 closest=none" in out
    assert "pdf=2 unreadable (ValueError)" in out
    assert "secretmessage" not in "\n".join(out)


def test_no_roots():
    assert ud.diagnose(Path("unused.db"), 2026, ()) == [
        "FY2026 unparsed-diag: no pdf roots (pass --pdf-root DIR)"]


@pytest.mark.parametrize("text,expected", [
    ("Statement Period: 05/01/2026 through 05/31/2026", "2026-05"),
    ("January 31, 2026 - February 28, 2026", "2026-02"),
    ("Period: 2026-05-01 to 2026-05-31", "2026-05"),
    ("Closing Date 02/27/26", "2026-02"),
    ("May 2026 Statement", "2026-05"),
    ("invoice 12/45 total", "none"),
])
def test_period_guess(text, expected):
    assert ud.period_guess(text) == expected


def test_conditions_months_and_hints(setup, monkeypatch):
    root, add = setup
    broker = _fake_parser(monkeypatch, "broker_z", ["SYNTHBROKER"])
    monkeypatch.setattr(ud, "_parsers", lambda: {"broker_z": broker})
    broker.can_parse = classmethod(lambda cls, text: False)
    add("a.pdf", "SynthBroker ActivityStatement\nAs of 02/28/2026\n"
                 "Trade date 2026-02-03 and 2026-01-15\nForm 1099 Consolidated 9,876.54\n")
    out = ud.diagnose(Path("unused.db"), 2026, (root,))
    assert "pdf=1 parser=broker_z cond=token_1 ok=True nospace_ok=True" in out
    assert "pdf=1 parser=broker_z cond=title_phrase ok=False nospace_ok=True" in out
    assert "pdf=1 period_candidates=2026-02:1" in out
    assert "pdf=1 date_months=2026-02:2,2026-01:1" in out
    assert "pdf=1 doc_hints=form,consolidated,trade" in out
    assert all(DIAG_LINE.fullmatch(ln) for ln in out)
    assert "synth" not in "\n".join(out).lower()
