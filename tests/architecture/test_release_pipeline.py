"""X-14: the release pipeline runs before merge, publishes only from main, and keeps no
inline assertions in workflow YAML (they live in pytest, where the dev branch runs them)."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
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


# ── X-23: Python artifacts hold tracked files only, and are checked before upload ────────
_ARTIFACT_JOBS = ["build-core", "build-cli", "build-mcp"]


def _package_step(job: str) -> str:
    steps = _release()["jobs"][job]["steps"]
    return next(s["run"] for s in steps if s.get("name", "").startswith("Package "))


def test_python_artifacts_are_built_from_tracked_files():
    for job in _ARTIFACT_JOBS:
        script = _package_step(job)
        assert "git archive" in script, job
        assert not re.search(r"^\s*(zip|tar)\s", script, re.M), f"{job}: packs the working folder"


def test_repro_check_uses_the_same_packer():
    text = (ROOT / ".github/workflows/repro-check.yml").read_text(encoding="utf-8")
    assert text.count("git archive --format=zip") == 2
    assert not re.search(r"\|\s*sort\s*\|\s*zip\b", text)


def test_release_checks_artifact_contents_before_upload():
    for job in _ARTIFACT_JOBS:
        steps = _release()["jobs"][job]["steps"]
        runs = [str(s.get("run", "")) for s in steps]
        package = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Package "))
        checks = [i for i, r in enumerate(runs)
                  if r.startswith("python scripts/check_artifact_contents.py dist-")]
        upload = next(i for i, s in enumerate(steps) if "upload-artifact" in s.get("uses", ""))
        assert checks and package < checks[0] < upload, job
        assert "continue-on-error" not in steps[checks[0]]


@pytest.mark.skipif(
    sys.platform == "win32" or not (shutil.which("bash") and shutil.which("git")),
    reason="runs the workflow's bash package steps",
)
@pytest.mark.parametrize("job", _ARTIFACT_JOBS)
def test_package_step_leaves_local_files_out(tmp_path, job):
    """Run the real package script in a synthetic repo that also holds local-only files."""
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(tmp_path),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    repo = tmp_path / "repo"

    def put(rel: str) -> None:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("synthetic\n", encoding="utf-8")

    def run(*cmd: str) -> None:
        subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True)

    for rel in ["ledger_agent/__init__.py", "ledger_agent/core/a.py", "ledger_agent/mcp/a.py",
                "ledger_agent/bridge/a.py", "packaging/core/a.txt", "packaging/mcp/a.txt",
                "LICENSE", "requirements.txt", "requirements.lock", "private/a.example.py",
                "tests/t.py", "webapp/w.txt"]:
        put(rel)
    run("git", "init", "-q")
    run("git", "add", "-A")
    run("git", "commit", "-qm", "synthetic")
    local = ["private/institutions.py", ".env", "data/db/x.db", "statements/x.pdf",
             "backup.csv", "ledger_agent/core/local.db", "ledger_agent/mcp/.env"]
    for rel in local:
        put(rel)

    run("bash", "-e", "-c", _package_step(job).replace("${{ env.VERSION }}", "0.0.0"))
    (artifact,) = (repo / f"dist-{job.removeprefix('build-')}").iterdir()
    assert artifact.name.startswith("ledger-agent-") and "-v0.0.0." in artifact.name
    checker = ROOT / "scripts" / "check_artifact_contents.py"
    run(sys.executable, str(checker), str(artifact), "--repo", str(repo))
    if artifact.suffix == ".zip":
        with zipfile.ZipFile(artifact) as zf:
            names = set(zf.namelist())
    else:
        with tarfile.open(artifact) as tf:
            names = set(tf.getnames())
        assert not any(n.startswith(("tests", "webapp")) for n in names)
    assert "ledger_agent/core/a.py" in names
    assert not names & set(local)
