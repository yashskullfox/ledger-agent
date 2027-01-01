"""
Q-07: MCP stdio framing (``mcp/transport_stdio.py``, ``mcp/__main__.py`` and the
stdio loop they serve).  Synthetic values only.
"""
from __future__ import annotations

import io
import json
import os
import runpy
import subprocess
import sys

import pytest

import ledger_agent.mcp.server as server
import ledger_agent.mcp.tools as tools
from ledger_agent.mcp import transport_stdio as stdio

ACCOUNT = "".join(str(i % 10) for i in range(1, 13))  # synthetic 12-digit run


def _stdin(monkeypatch, text):
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def _frames(out: str) -> list[dict]:
    """Every stdout line must be one JSON-RPC object."""
    frames = [json.loads(line) for line in out.splitlines()]
    assert all(f["jsonrpc"] == "2.0" for f in frames)
    return frames


def _serve(monkeypatch, capsys, *lines):
    _stdin(monkeypatch, "".join(line + "\n" for line in lines))
    server.serve_stdio()
    return _frames(capsys.readouterr().out)


def _req(method, msg_id=1, **params):
    return json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})


def test_read_message_skips_blank_lines_and_returns_none_only_at_eof(monkeypatch):
    _stdin(monkeypatch, '\n   \n{"id": 1}\n')
    assert stdio.read_message() == {"id": 1}
    assert stdio.read_message() is None


def test_read_message_raises_on_malformed_line(monkeypatch):
    _stdin(monkeypatch, "{nope\n")
    with pytest.raises(json.JSONDecodeError):
        stdio.read_message()


def test_writers_emit_one_frame_per_line(capsys):
    stdio.respond(1, {"text": "two\nlines"})
    stdio.error("a", -32601, "Method not found")
    ok, err = _frames(capsys.readouterr().out)
    assert ok == {"jsonrpc": "2.0", "id": 1, "result": {"text": "two\nlines"}}
    assert err["id"] == "a" and err["error"]["code"] == -32601


def test_malformed_line_gets_parse_error_and_the_loop_continues(monkeypatch, capsys):
    bad, pong = _serve(monkeypatch, capsys, "{nope " + ACCOUNT, "", _req("ping", 2))
    assert bad["id"] is None and bad["error"]["code"] == -32700
    assert ACCOUNT not in json.dumps(bad)
    assert pong == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_unknown_method_errors_but_notifications_are_silent(monkeypatch, capsys):
    frames = _serve(
        monkeypatch, capsys,
        _req("no/such", 7),
        json.dumps({"jsonrpc": "2.0", "method": "no/such"}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
    )
    assert len(frames) == 1
    assert frames[0]["id"] == 7 and frames[0]["error"]["code"] == -32601


def test_non_object_message_fails_closed(monkeypatch, capsys):
    (frame,) = _serve(monkeypatch, capsys, f'["{ACCOUNT}"]')
    assert "error" in frame and ACCOUNT not in json.dumps(frame)


@pytest.mark.parametrize("allow_pii", [False, True])
def test_tool_results_are_redacted_unless_the_caller_opts_in(monkeypatch, capsys, allow_pii):
    monkeypatch.setattr(
        tools, "call_tool",
        lambda name, args, allow_pii=False: json.dumps({"memo": f"account {ACCOUNT}"}),
    )
    params = {"name": "t", "arguments": {}}
    if allow_pii:
        params["_meta"] = {"allow_pii": True}
    (frame,) = _serve(monkeypatch, capsys, _req("tools/call", 1, **params))
    assert (ACCOUNT in frame["result"]["content"][0]["text"]) is allow_pii


def test_main_module_runs_the_server_entry_point(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "main", lambda: calls.append(True))
    runpy.run_module("ledger_agent.mcp", run_name="__main__")
    assert calls == [True]


def test_process_stdout_carries_only_json_rpc(tmp_path):
    env = {
        "PATH": os.defpath,
        "HOME": str(tmp_path),
        "FI_DATA_DIR": str(tmp_path),
        "FI_DB_PATH": str(tmp_path / "t.db"),
        "FI_MEMORY_FILE": str(tmp_path / "memory.json"),
        "FI_AUDIT_DIR": str(tmp_path / "audit"),
        "FI_AI_BACKEND": "local",
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.dirname(server.__file__))),
    }
    for name in ("SYSTEMROOT", "TEMP", "TMP"):
        if name in os.environ:
            env[name] = os.environ[name]
    proc = subprocess.run(
        [sys.executable, "-m", "ledger_agent.mcp", "--debug"],
        input="\n".join([_req("initialize", 1), "garbage", _req("tools/list", 2)]) + "\n",
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60,
    )
    assert proc.returncode == 0
    init, bad, listed = _frames(proc.stdout)
    assert init["result"]["serverInfo"]["name"] == server.SERVER_NAME
    assert bad["error"]["code"] == -32700
    assert listed["result"]["tools"]
