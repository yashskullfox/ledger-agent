"""Q-07 follow-ups: the audit log is always redacted, links are never purged, MCP error codes."""
from __future__ import annotations

from pathlib import Path

import pytest

from ledger_agent.core import audit, cleanup, config, privacy
from ledger_agent.mcp import server


@pytest.mark.parametrize("ack", ["", "I_understand_the_risk"])
def test_passthrough_never_reaches_the_audit_log(monkeypatch, ack):
    monkeypatch.setattr(config, "AI_EGRESS_MODE", "passthrough")
    monkeypatch.setattr(config, "AI_EGRESS_MODE_ACK", ack)
    ssn = "-".join(("123", "45", "6789"))
    out, _ = privacy.redact(f"SSN {ssn}", scope="log")
    assert ssn not in out


def test_home_directory_is_not_written():
    inside = Path.home() / "x" / "audit"
    assert audit._without_home(inside) == "~/x/audit"


def test_linked_cache_root_is_left_alone(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("x", encoding="utf-8")
    link = tmp_path / "cache"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted here")
    assert cleanup._purge_directory(link) == 0
    assert (target / "keep.txt").exists()


@pytest.mark.parametrize("msg, code, msg_id", [
    ([1], -32600, None), ("x", -32600, None),
    ({"id": 3, "method": "tools/call", "params": [1]}, -32602, 3),
])
def test_malformed_requests(msg, code, msg_id):
    got = server._dispatch(msg)
    assert (got["error"]["code"], got["id"]) == (code, msg_id)
