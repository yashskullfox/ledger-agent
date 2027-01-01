# ledger-agent

> Four-form financial intelligence platform for ENTITY_A.
> One source tree → Core library · CLI · MCP server · Spring Boot webapp.

---

## Four Forms at a Glance

| Form                       | What it is                                                                                              | Entry point                                       | Install                               |
|----------------------------|---------------------------------------------------------------------------------------------------------|---------------------------------------------------|---------------------------------------|
| **A — Core library**       | Pure-Python engine: parsers, classifiers, accounting, tax, reporting. No UI, no network.                | `import ledger_agent.core.api`                    | `pip install ledger-agent-core`       |
| **B — CLI runner**         | Interactive terminal UI; reads a folder, prompts when needed, writes CSV/JSON exports.                  | `ledger` shell command · `./run.sh`               | `pip install ledger-agent-cli`        |
| **C — MCP server**         | Spec-compliant MCP (stdio + HTTP). Privacy firewall on every egress.                                    | `ledger-agent-mcp` · `python -m ledger_agent.mcp` | `pip install "ledger-agent[http]"`    |
| **D — Spring Boot webapp** | Self-contained fat jar — Spring Boot + embedded Python bridge. No install needed on the user's machine. | `java -jar ledger-agent-webapp.jar`               | download fat jar from GitHub Releases |

All four forms are built from this single repository and produce **identical numbers** for every report.

---

## Quick Start

### Form B — CLI (most common)

```bash
# Unix
git clone https://github.com/your-org/ledger-agent.git
cd ledger-agent
./run.sh scan ~/Downloads/statements/     # coverage wizard + batch import
./run.sh balance 2025                     # year-end balance sheet
./run.sh summary 2025                     # high-level customer summary
./run.sh form1065 2025                    # Form 1065 partnership return
./run.sh k1 2025 --partner partner_1      # Schedule K-1
./run.sh tax 2025                         # quarterly tax estimate
./run.sh reconcile 2025                   # inter-account reconciliation

# Windows
run.bat scan C:\Users\you\statements
```

### Form C — MCP server (AI agents / Claude Desktop)

```bash
pip install ledger-agent
ledger-agent-mcp                          # stdio transport (default)
```

**HTTP transport** (streamable-HTTP on `http://127.0.0.1:7337/mcp`) requires a bearer token of
at least 32 characters and refuses to start without one. It also needs `uvicorn`, provided by
the `http` extra (`pip install "ledger-agent[http]"`, or `pip install uvicorn`):

```bash
pip install "ledger-agent[http]"
export FI_MCP_HTTP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
ledger-agent-mcp --transport http         # binds 127.0.0.1:7337 only
# client: POST /mcp with "Authorization: Bearer $FI_MCP_HTTP_TOKEN"
#         and "Content-Type: application/json" (body <= 1 MiB)
```

The HTTP server sends no CORS headers and rejects browser requests (any `Origin` header → 403,
`OPTIONS` → 405). Binding a non-loopback `--host` requires `FI_MCP_HTTP_ALLOW_REMOTE=1`.

**Claude Desktop config** (`~/.claude/claude_desktop_config.json`):
```json
{
  "mcpServers": {
    "ledger-agent": {
      "command": "ledger-agent-mcp"
    }
  }
}
```

### Form D — Spring Boot webapp

```bash
java -jar ledger-agent-webapp-v2.1.0-linux-x86_64.jar
# → opens http://localhost:8080 in your browser
```

No Python, Maven, or any other dependency needed on the user's machine.

---

## Eight Core Operations

All four forms expose the same eight operations (mapped to `ledger_agent.core.api`):

| Operation              | CLI         | MCP tool                 | Java bridge                      |
|------------------------|-------------|--------------------------|----------------------------------|
| Import PDF statements  | `scan`      | `import_statements`      | `bridge.importStatements()`      |
| Balance sheet          | `balance`   | `generate_balance_sheet` | `bridge.generateBalanceSheet()`  |
| Form 1065              | `form1065`  | `generate_form_1065`     | `bridge.generateForm1065()`      |
| Schedule K-1           | `k1`        | `generate_k1`            | `bridge.generateK1()`            |
| PTE tax estimate       | `tax`       | `pte_estimate`           | `bridge.pteEstimate()`           |
| Reconciliation         | `reconcile` | `reconcile_year`         | `bridge.reconcileYear()`         |
| Customer Summary       | `summary`   | `build_customer_summary` | `bridge.buildCustomerSummary()`  |
| Self-audit (CPA checks)| `audit`     | `audit_year`             | `bridge.call("audit_year", …)`   |

---

## CLI Reference (Form B)

```
ledger <command> [args] [flags]

Commands
  scan      [FOLDER]        Coverage wizard + batch PDF import
  balance   [YEAR]          Balance sheet (default: latest year with statements)
  summary   [YEAR]          High-level customer-readable summary
  form1065  [YEAR]          Form 1065 partnership return summary
  k1        [YEAR]          Schedule K-1 (--partner partner_1|partner_2)
  tax       [YEAR]          Quarterly PTE tax estimate
  reconcile [YEAR]          Inter-account transfer reconciliation
  audit     [YEAR]          CPA-style self-audit (pass / warn / fail per check)

Aliases: s b f1 k t r su a

Flags
  --no-prompt               CI mode (no interactive prompts, JSON to stdout)
  --allow-partial           Skip R-45 12-month completeness gate
  --partner partner_1|partner_2      Partner for k1 command

Legacy pass-through (main.py)
  mcp  context  classify  memory  setup  import  transactions
```

---

## MCP Tools (Form C)

Eight tools, one per core operation. Privacy firewall (R-46) applied to every response:

| Tool                     | Description                                          |
|--------------------------|------------------------------------------------------|
| `import_statements`      | Scan folder for PDFs, parse and persist. Idempotent. |
| `generate_balance_sheet` | GAAP-style year-end balance sheet.                   |
| `generate_form_1065`     | Form 1065 partnership return data.                   |
| `generate_k1`            | Schedule K-1 for `partner_1` or `partner_2`.           |
| `pte_estimate`           | Entity-level state PTET estimate + quarterly schedule. Optional `basis`: `auto` (default; quarter-to-date unless all 12 months are covered) or `full_year`. |
| `reconcile_year`         | Inter-account transfer reconciliation.               |
| `build_customer_summary` | High-level summary (W27 contract).                   |
| `audit_year`             | Self-audit: tie-out, continuity, coverage, K-1 tie.  |

Pass `_meta: { allow_pii: true }` in a tool call to bypass the PII redaction filter. Over the
HTTP transport this flag is honoured only when the server was started with `FI_MCP_ALLOW_PII=1`;
otherwise it is ignored and the response is redacted. The stdio transport is unchanged.

---

## Environment Variables

| Variable                        | Default                 | Description                                       |
|---------------------------------|-------------------------|---------------------------------------------------|
| `FI_AI_BACKEND`                 | `local`                 | `local` / `openai` / `gemini` / `anthropic` / `openai_compatible` / `ollama` |
| `FI_DB_PATH`                    | `data/db/financials.db` | SQLite database path                              |
| `FI_STATEMENTS_DIR`             | `data/statements/`      | Default statements folder                         |
| `FI_AI_EGRESS_MODE`             | `redact`                | `redact` / `strict` / `mock` / `passthrough`      |
| `FI_OPENAI_API_KEY`             | —                       | Required if backend=openai                        |
| `FI_GEMINI_API_KEY`             | —                       | Required if backend=gemini                        |
| `FI_ANTHROPIC_API_KEY`          | —                       | backend=anthropic (`ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` also accepted) |
| `FI_OPENAI_BASE_URL`            | —                       | Endpoint for backend=openai_compatible / ollama (key optional) |
| `FI_AUTO_CLASSIFY_THRESHOLD`    | `85`                    | Fuzzy match score for auto-classification         |
| `FI_LOCAL_CONFIDENCE_THRESHOLD` | `0.65`                  | Escalation threshold to remote AI                 |
| `FI_LOG_LEVEL`                  | `INFO`                  | `DEBUG` / `INFO` / `WARNING` / `ERROR`            |
| `FI_STATE_TAX_RATE`             | `0.05`                  | Entity-level state PTET rate                      |
| `LEDGER_PYTHON_HOME`            | —                       | Python home for Form D fat jar runtime extraction |

---

## Running Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt

# Full suite (514+ tests)
pytest

# Architecture purity (zero CLI/UI imports in core)
pytest tests/architecture/test_core_purity.py -q

# MCP privacy firewall
pytest tests/unit/test_mcp_privacy_unit.py -q

# CPA parity gate (requires private corpus)
FI_CPA_CORPUS_PATH=statements/2024.txt \
  pytest -m parity tests/integration/test_2024_cpa_parity.py -q
```

---

## Supported Institutions

| Institution          | Statement Type                | Parser               |
|----------------------|-------------------------------|----------------------|
| BANK_X               | Simple Business Checking      | `bank_x_checking`    |
| BROKER_Y             | Brokerage / Investment Report | `broker_y_brokerage` |
| BANK_X3              | Business Complete Checking    | `bank_x3_checking`   |
| BANK_X2              | Business Checking             | `bank_x2_checking`   |
| BANK_X4              | Business Essentials Checking  | `bank_x4_checking`   |
| BANK_X4              | Business Credit Card          | `bank_x4_creditcard` |
| BROKER_Z             | Activity Statement            | `broker_z`           |

**Adding a new institution:** create `parsers/my_bank.py`, subclass `BaseStatementParser`,
decorate with `@ParserRegistry.register`. The parser is auto-discovered — no other edits needed.

---

## Project Structure

```
ledger-agent/
├── run.sh                    Bootstrap launcher (Unix)
├── pyproject.toml            Root package metadata (v2.1.0)
├── ledger_agent/
│   ├── core/                 Form A — Pure core library
│   │   ├── api.py            Eight public functions (single source of truth)
│   │   ├── parsers/          PDF parser plugins
│   │   ├── intelligence/     Classification and AI backend
│   │   └── accounting/       GAAP building blocks
│   ├── cli/                  Form B — Typer CLI
│   ├── mcp/                  Form C — MCP server
│   └── bridge/               Java↔Python JSON-RPC bridge
├── webapp/                   Form D — Spring Boot webapp
└── tests/                    Integration & unit tests
```

See [STRUCTURE.md](STRUCTURE.md) for the full architecture guide.

---

## Security & Privacy

- **R-46 PII firewall** — all MCP egress passes through `core/privacy.py`; account numbers, SSNs,
  EINs, and partner names are redacted before any response leaves the host.
- **R-45 completeness gate** — year-end outputs refuse to generate when a month × institution is
  missing unless `--allow-partial` is passed.
- No secrets in code — all config via environment variables.
- `data/` is gitignored — statements, database, and exports never commit.

---

## License

MIT License — see [LICENSE](LICENSE).

> This software is for personal financial organization only. It is not a substitute for
> professional accounting, tax, or investment advice. Always consult a qualified CPA.
