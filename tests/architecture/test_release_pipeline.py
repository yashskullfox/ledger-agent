"""X-14: the release pipeline runs before merge, publishes only from main, and keeps no
inline assertions in workflow YAML (they live in pytest, where the dev branch runs them)."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

# Core API operation -> MCP tool name (only where they differ).
_TOOL_NAME = {"build_customer_summary": "customer_summary"}
_CORE_OPS = [
    "import_statements", "generate_balance_sheet", "generate_form_1065", "generate_k1",
    "pte_estimate", "reconcile_year", "build_customer_summary", "audit_year",
]


def _release() -> dict:
    doc = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    doc["on"] = doc.pop(True, doc.get("on"))  # PyYAML parses bare `on` as True
    return doc


def test_core_api_has_all_operations():
    import ledger_agent.core.api as api

    for fn in _CORE_OPS:
        assert callable(getattr(api, fn)), fn


def test_mcp_tool_set_matches_core_api_operations():
    from ledger_agent.mcp.tools import TOOL_SCHEMAS

    names = {t["name"] for t in TOOL_SCHEMAS}
    assert names == {_TOOL_NAME.get(op, op) for op in _CORE_OPS}


def test_release_runs_on_pull_request_and_main_push():
    on = _release()["on"]
    assert "main" in on["pull_request"]["branches"]
    # Same pattern as tests.yml: the PR run builds the merge result main will get, so a
    # green PR means a green main; pushing to every branch too would only double runs.
    assert on["push"]["branches"] == ["main"]


def test_publish_job_only_on_release_main_push_or_real_dispatch():
    cond = " ".join(str(_release()["jobs"]["release"]["if"]).split())
    assert "github.event_name == 'release'" in cond
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in cond
    # X-17: a manual dispatch publishes only from main, and only when dry_run is explicitly 'false'.
    assert ("github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' && "
            "github.event.inputs.dry_run != 'true'") in cond
    # No bare negative clause (e.g. `!= 'workflow_dispatch'`) that would admit PRs or branches.
    assert "event_name !=" not in cond

    def evaluate(event: str, ref: str, dry: str = "false") -> bool:
        py = (cond.replace("github.event_name", "ev").replace("github.ref", "ref")
              .replace("github.event.inputs.dry_run", "dry")
              .replace("&&", " and ").replace("||", " or "))
        return bool(eval(py, {}, {"ev": event, "ref": ref, "dry": dry}))  # noqa: S307

    assert not evaluate("pull_request", "refs/pull/1/merge")
    assert not evaluate("push", "refs/heads/feature")
    assert evaluate("push", "refs/heads/main")
    assert evaluate("release", "refs/tags/v1")
    assert not evaluate("workflow_dispatch", "refs/heads/x", "true")
    assert not evaluate("workflow_dispatch", "refs/heads/development", "false")  # X-17
    assert not evaluate("workflow_dispatch", "refs/heads/main", "true")
    assert evaluate("workflow_dispatch", "refs/heads/main", "false")


def test_manual_dispatch_defaults_to_dry_run():
    """X-17: 'Run workflow' without touching the inputs never publishes."""
    on = _release().get("on") or _release().get(True)
    assert on["workflow_dispatch"]["inputs"]["dry_run"]["default"] == "true"


def test_no_workflow_has_inline_python_assertion():
    pat = re.compile(r"python3?\s+-c\s+(\"[^\"]*\"|'[^']*')", re.S)
    for wf in WORKFLOWS:
        for m in pat.finditer(wf.read_text(encoding="utf-8")):
            assert not re.search(r"\bassert\b", m.group(1)), f"{wf.name}: inline python assert"


def test_no_workflow_runs_a_bare_mvn_and_the_wrapper_is_pinned():
    """X-20: Maven comes from the tracked wrapper, never the runner image's own `mvn`."""
    bare = re.compile(r"(^|[\s;&|(])mvn(\s|$)")
    for wf in WORKFLOWS:
        doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
        for job in doc["jobs"].values():
            for step in job.get("steps", []):
                for line in str(step.get("run", "")).splitlines():
                    assert not bare.search(line), f"{wf.name}: bare mvn: {line.strip()[:60]}"
    assert (ROOT / "webapp/.mvn/wrapper/maven-wrapper.properties").is_file()


def test_all_workflows_parse():
    for wf in WORKFLOWS:
        assert yaml.safe_load(wf.read_text(encoding="utf-8")), wf.name


# ── X-16: the Form D wire names stay in step with the core operations ────────────────────
_WEBAPP = ROOT / "webapp" / "src" / "main"
_WIRE_FOR_OP = {
    "import_statements": ["import"],
    "generate_balance_sheet": ["balance_sheet"],
    "generate_form_1065": ["form1065"],
    "generate_k1": ["k1_partner_1", "k1_partner_2"],
    "pte_estimate": ["tax_estimate"],
    "reconcile_year": ["reconcile"],
    "build_customer_summary": ["customer_summary"],
    "audit_year": ["audit_year"],
}


def _enum_wires() -> list[str]:
    src = (_WEBAPP / "java/com/ledgeragent/service/ReportType.java").read_text(encoding="utf-8")
    return re.findall(r'^\s+[A-Z0-9_]+\("([a-z0-9_]+)"\)[,;]', src, flags=re.M)


def test_core_ops_table_covers_every_core_op():
    assert set(_WIRE_FOR_OP) == set(_CORE_OPS)


def test_every_core_op_has_a_webapp_wire_name():
    wires = set(_enum_wires())
    assert wires, "no wire names parsed from ReportType.java"
    missing = [op for op, ws in _WIRE_FOR_OP.items() if not set(ws) <= wires]
    assert not missing, f"core ops without a ReportType wire name: {missing}"
    extra = wires - {w for ws in _WIRE_FOR_OP.values() for w in ws}
    assert not extra, f"ReportType wire names with no core op: {sorted(extra)}"


def test_html_report_options_match_report_type():
    html = (_WEBAPP / "resources/templates/index.html").read_text(encoding="utf-8")
    options = re.findall(r'<option value="([a-z0-9_]+)"', html)
    assert set(options) == set(_enum_wires())
    assert len(options) == len(set(options))
