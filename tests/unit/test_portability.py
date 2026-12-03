"""Cross-platform portability checks (X-01). Static, so they run on any OS."""
from __future__ import annotations

import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "ledger_agent"
_BINARY = set("b")


def _mode_of(call: ast.Call, pos: int) -> str | None:
    node = call.args[pos] if len(call.args) > pos else None
    for kw in call.keywords:
        if kw.arg == "mode":
            node = kw.value
    if node is None:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None  # dynamic; cannot judge


def _has_encoding(call: ast.Call, pos: int) -> bool:
    if any(k.arg == "encoding" or k.arg is None for k in call.keywords):
        return True
    return len(call.args) > pos


def scan_text_mode_io(root: Path = ROOT) -> list[str]:
    findings: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            bad = False
            if isinstance(f, ast.Name) and f.id == "open":
                mode = _mode_of(node, 1)
                bad = (mode is not None and not (_BINARY & set(mode))
                       and not _has_encoding(node, 3))
            elif isinstance(f, ast.Attribute) and f.attr == "open":
                mode = _mode_of(node, 0)  # Path.open(mode, buffering, encoding)
                recv = getattr(f.value, "id", "")
                bad = (mode is not None and not (_BINARY & set(mode))
                       and not _has_encoding(node, 2)
                       and recv not in {"os", "io", "webbrowser", "zf", "zipfile"})
            elif isinstance(f, ast.Attribute) and f.attr in {"read_text", "write_text"}:
                bad = not _has_encoding(node, 1)
            if bad:
                findings.append(f"{path.relative_to(ROOT.parent)}:{node.lineno}")
    return findings


def test_no_text_mode_io_without_encoding():
    assert scan_text_mode_io() == []


def test_cleanup_without_geteuid(monkeypatch):
    from ledger_agent.core import cleanup

    if hasattr(os, "geteuid"):
        monkeypatch.delattr(os, "geteuid")
    assert isinstance(cleanup._purge_process_scratch(), int)
    cleanup.cycle_cleanup()
