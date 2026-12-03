"""P-08: passthrough egress mode is loud (WARNING + audit event, once per process)."""
import logging

import pytest

from ledger_agent.core import audit as audit_mod
from ledger_agent.core import config as cfg
from ledger_agent.core import privacy


@pytest.fixture
def events(monkeypatch):
    got = []
    monkeypatch.setattr(audit_mod, "audit", lambda event, **f: got.append((event, f)))
    monkeypatch.setattr(privacy._PassthroughState, "announced", False)
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE_ACK", "I_understand_the_risk")
    return got


def _warnings(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "passthrough" in r.getMessage()]


def test_passthrough_warns_and_audits_once(monkeypatch, caplog, events):
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "passthrough")
    with caplog.at_level(logging.DEBUG, logger="fi.privacy"):
        for _ in range(3):
            assert privacy.redact("hello")[0] == "hello"
    assert len(_warnings(caplog)) == 1
    assert events == [("privacy.passthrough_enabled", {"mode": "passthrough"})]


def test_audit_failure_does_not_break_egress(monkeypatch, events):
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "passthrough")

    def boom(event, **f):
        raise OSError("disk")

    monkeypatch.setattr(audit_mod, "audit", boom)
    assert privacy.redact("hello")[0] == "hello"


@pytest.mark.parametrize("mode", ["redact", "strict", "mock"])
def test_other_modes_silent(monkeypatch, caplog, events, mode):
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", mode)
    with caplog.at_level(logging.DEBUG, logger="fi.privacy"):
        privacy.redact("hello")
    assert not _warnings(caplog)
    assert events == []


def test_privacy_status_reports_mode(monkeypatch):
    monkeypatch.setattr(cfg, "AI_EGRESS_MODE", "passthrough")
    assert privacy.privacy_status()["egress_mode"] == "passthrough"
