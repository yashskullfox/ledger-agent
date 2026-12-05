# AGENTS.md — ledger-agent
> Pseudonyms only in tracked files: `ENTITY_A`, `PARTNER_1/2`, `BANK_X/X2/X3/X4`, `BROKER_Y/Z`, `TICKER_SEC1/2`, `acct_****1234`.  
> Real values live in `data/`, `statements/`, `private/` (all gitignored).  
> **Last reviewed 2026-12-02.** Board → `docs/board.md`. Work record → `docs/requirement-and-review-feedback.md`. Consultant onboarding → `docs/REQUIREMENTS.md`.

---

## 1. Three rules (read before touching anything)

1. **Never mark ✅ without on-disk evidence.** `grep`/`ls`/run the test. The 2026-05-14 hardening pass re-opened ~19 fabricated rows — don't repeat this.
2. **Privacy contract (R-73/R-74) overrides everything.** No real entity, partner, bank, ticker, account number, or cent-precise figure in any tracked artefact. Use `config/redaction_corpus.yaml`. Run `python scripts/check_doc_redaction.py --staged` before every commit.
3. **PII firewall fails closed.** Raw PII must not leave the host without `allow_pii=True`. Accidental egress to a model provider, stdout, or disk outside `data/` is a P0 incident.

---

## 2. Project overview

Partnership accounting tool for a US LLC filing Form 1065. Reads PDF statements → classifies transactions → produces balance sheets, K-1s, Form 1065, PTE tax estimates. Ships as **four forms** from one core (R-50):

| Form | Entry point |
|---|---|
| A — Python library | `import ledger_agent.core.api` |
| B — CLI | `./run.sh balance 2025` |
| C — MCP server | `ledger-agent-mcp` |
| D — Spring Boot jar | `java -jar ledger-agent-webapp-*.jar` |

All four forms must produce identical numbers. Divergence > $1 is P0 (R-51 / ARCH-32).

---

## 3. Setup & test

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q                                               # 2459 passed; integration + architecture 251 (2026-12-04)
python scripts/check_doc_redaction.py --strict --all-tracked  # must stay at 0 hits
```

The 0-skipped result holds only when `data/db/financials.db` exists. `tests/integration/conftest.py` points `FI_DB_PATH` at that real database and **skips every integration module when it is absent** (a fresh clone, or CI). In that case, skips are expected, not a regression.

`private/institutions.py` (gitignored) must be populated from `private/institutions.example.py` (tracked; pseudonymous keys, empty token lists) for parsers to detect real PDFs. Without it, all 7 parsers return `can_parse=False`.

---

## 4. Layout

Everything lives under `ledger_agent/` (`core/` = engine: `api.py`, `database.py`, `parsers/`, `accounting/`, `intelligence/`, `reports/`, `privacy.py`, `audit.py`; plus `cli/`, `mcp/`, `bridge/`). There are no top-level `core/`, `accounting/`, `intelligence/`, `parsers/` or `reports/` directories (`test_core_purity.py` asserts this). Root `config.py` is a shim re-exporting `ledger_agent/core/config.py`. Full layout: `STRUCTURE.md`. If any doc disagrees with disk, disk wins.

---

## 5. Current work

The sprint board is `docs/board.md` (read it on resume). Each card is in `docs/cards/<ID>.md`; finished cards are in `docs/cards/done/`. The orchestrator playbook is `docs/concertmaster.md`, and the owner commits. Older ticket history (ARCH-25…32, W15–W31, T4–T17) is in `docs/archive/agents-layout-and-tickets-2026-12-02.md`.

---

## 6. Coding rules

- **Core purity (ARCH-02):** `ledger_agent/core/` must NOT import `cli`, `rich`, `click`, `typer`, `requests`, `httpx`, `fastapi`, `flask`, `questionary`, `colorama`. Verified by `test_core_purity.py`.
- **Single source of truth:** All seven core operations live in `ledger_agent.core.api`. Forms B/C/D are thin wrappers — no reimplementation.
- **Schema changes:** bump `SCHEMA_VERSION` in `database.py` and add a migration block in `init_db()`. Never rename existing columns.
- **Parser registration:** subclass `BaseStatementParser`, decorate with `@ParserRegistry.register`. Detection tokens from `private/institutions.py` only.
- **Classification:** call `TransactionRepo.update_coa_with_meta()` at classify time. Never classify at report time.
- **Coverage:** every account must appear in `consumed_snapshots` or `skipped_snapshots`. Silent drops are forbidden.
- **Ruff** (`pyproject.toml`) — run before committing. Target `py310`, line-length 100.

---

## 7. Commit rules

- Conventional commits only (`feat:`, `fix:`, `refactor:`, `docs:` etc.).  
- Stage explicit paths — never `git add -A`.  
- Never `--no-verify`. Fix the scanner hit; add `# redaction: allow` only for genuine false positives.  
- Forbidden in any commit: real names, cent-precise figures near financial nouns, account numbers, anything under `data/`, `statements/`, `private/`, `*.pdf`, `*.db`, `*.xlsx`, `*.csv`.

---

## 8. Forbidden patterns (grounds for rejection)

1. ✅ flip without on-disk verification (`grep`/`ls`/test).
2. Real name / figure / account number in any tracked file.
3. Raw PII read outside `allow_pii=True` opt-in.
4. Network egress (`requests`, `httpx`) anywhere in `ledger_agent/core/`.
5. Core-purity violation (see §6).
6. Reimplementing core logic in B/C/D wrappers.
7. Agent code reading `private/pseudonym-map.local.md`.
8. Missing audit log on any tool-call exit path.
9. Bare `except:` or `except BaseException` in privacy/audit/cleanup.
10. Echoing matched values in scanner/error output — pattern is `path:line:category` only.

---

## 9. Quick reference

| Need | File |
|---|---|
| **Docs hub (start here)** | `docs/README.md` (by role) |
| Sprint board (read on resume) | `docs/board.md` · cards in `docs/cards/<ID>.md` |
| Concertmaster / orchestrator playbook | `docs/concertmaster.md` |
| Work record / card log (append-only; don't read on resume) | `docs/requirement-and-review-feedback.md` |
| Customer output contract | `docs/customer-summary-contract.md` |
| Pseudonym corpus | `config/redaction_corpus.yaml` |
| Privacy/redaction policy | `docs/redaction-policy.md` |
| Parity diagnostic | `docs/parity-divergence.md` |
| Schema version | `ledger_agent/core/database.py` `SCHEMA_VERSION` |
| Core API | `ledger_agent/core/api.py` (8 functions: import_statements, generate_balance_sheet, generate_form_1065, generate_k1, pte_estimate, reconcile_year, build_customer_summary, audit_year) |
| MCP tool schemas | `ledger_agent/mcp/tools.py` `TOOL_SCHEMAS` (8 tools, incl. `audit_year`) |
| Audit log | `data/audit/run-<run_id>.jsonl` (override `FI_AUDIT_DIR`) |

*When in doubt, prefer honesty about what is and is not on disk.*
