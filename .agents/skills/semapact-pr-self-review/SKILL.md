---
name: semapact-pr-self-review
description: First-Principles, Security, and Clean Code self-review checklist for DaorynAI/semapact and DaorynAI/semapact-project pull requests. Activate before opening or updating a PR to catch fail-open bugs, cross-PR anti-replay/binding gaps, redaction bypasses, hostile-worktree subprocess flaws, state-machine/release-boundary leaks, Clean Code drift, and CI blind spots.
---

# SemaPact PR Self-Review Checklist

Run this 6-part audit **before** opening or updating a PR (and after fixing review comments). Passing local `pytest` alone is NOT sufficient.

## 1. Fail-Closed & Boundary Data Audit
Inspect every `except`, `getattr(..., default)`, SQL aggregate (`SUM`/`COUNT`), and empty-collection branch added or modified in the diff:
- **Zero fail-open fallbacks** in `governance/`, `verification/`, `workflow/`, `approval/`, `contractops/`, `run/`, or CI gate scripts: never write `except Exception: return 0 / None / True / False / "" / [] / () / {}`.
- **SQL & NULL semantics**: verify all-NULL aggregates (`SUM(...)` returning `NULL`) never silently coalesce to `0.0 == 0.0` (False-PASS).
- **Empty / partial checks**: 0 executed checks, skipped declared quality rules (`qualityId` mismatch), unsigned snapshots, or unsupported upstream flags (e.g., `include_failed_samples=False`) MUST fail closed.
- **Upstream exception normalization**: verify third-party exceptions (`datacontract-cli`, `duckdb`, `databricks-sdk`, `langgraph`) are mapped cleanly to `SemaPactError` / `ValidationError` rather than leaking raw tracebacks.

## 2. Cross-PR Seam, Identity & Anti-Replay Audit
Check every new CLI option, workflow input, check handler, checkpointer record, or receipt schema:
- **Exact bindings enforced**: verify `contract_id`, `candidate_revision_ref`, `base_revision_ref`, artifact SHA-256 digests, `data_slice`, `run_id`, and tool provenance (`semapact_git_sha` / `wheel_sha256` where applicable) are validated across *every* seam—not just recorded passively.
- **Immutable inputs**: any repo-relative path input (contract, companion artifact, control totals, workflow YAML) MUST pass strict allowlist validation (no leading `/`, `\`, `\x00`, `.`, `..`, unsafe chars) and be materialized from a pinned Git commit—never read blindly from an agent-mutable worktree.
- **No short-ref shadowing**: protected Git refs MUST resolve against fully-qualified `refs/...` (`refs/remotes/origin/main`, `refs/heads/main`), never bare `origin/main` or `HEAD`.

## 3. Single-Authority Redaction & Hostile-Worktree Security Audit
- **Single-authority redaction**: never write custom secret regexes (`bearer`, `dapi`, `ghp_`, `github_pat_`, `password=`, `api_key=`). Route ALL user/agent-facing errors, summaries, pointers (`location`, `rule_id`, `hint`), and persisted receipts through `semapact.verification.redaction` (`redact_text`, `redact_payload`).
- **Stdio isolation**: suppress or capture stdout/stderr from external DQ runners (`datacontract-cli`) so sample rows or SQL literals cannot leak into CI logs.
- **Subprocess hardening**: every `subprocess.run` / `check_output` / `check_call` / `call` MUST specify an explicit `timeout=`, capture errors cleanly into `ValidationError`, and—for `git`—strip `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`, set `GIT_TERMINAL_PROMPT=0`, verify `git cat-file -t` is `blob`, and enforce a byte-size cap (e.g. `<= 1 MiB`) before parsing.
- **Cloud/DB driver hygiene**: reuse connections across metrics within a run; explicitly cancel remote SQL statements on timeout; keep optional drivers (`duckdb`, `databricks`, `langgraph`) strictly lazy-imported.

## 4. State-Machine, Enum & Release-Boundary Audit
- **Closed enums over bare `str`**: governed fields (`required_operation`, `outcome`, `failure_class`, `terminal_state`, `governance_decision`) MUST use closed domain enums (`GovernanceOperation`, `CheckOutcome`, `TerminalState`, ...) or `Literal[...]`, with exhaustive outcome mapping (`semapact/interfaces/outcomes.py`).
- **No failure-to-success escapes**: non-success routes (`on_fail`, `on_block`, `on_timeout`, `on_cancel`) MUST NEVER target `COMPLETED`, and completion reachability must not rely on blocking/cancel edges.
- **Release boundary isolation**: candidate Test staging (`DEPLOY`) MUST stay strictly separate from formal `ContractRelease` publication (`PUBLISH` / `governance.approval`). `contract.status` (including `draft -> active`) is always governed and never auto-excluded.
- **Three-Store separation**: keep LangGraph checkpoints, Operational History (check receipts & trajectory telemetry), and the Git Governance Ledger (`.semapact/history/`) strictly separated.

## 5. Clean Code, DRY & Failure-Path Side-Effect Audit
- **No god functions or mega-closures**: decompose handlers/commands exceeding Ruff limits (`C901 <= 15`, `PLR0912 <= 15`, `PLR0915 <= 60`) into small, cohesive helpers; consolidate duplicated regexes (`_CHECK_ID_RE`, `_SHA256_RE`) and driver boilerplate.
- **No duplicate expensive executions**: avoid running the same cloud reconcile/DQ or workflow lint pass twice in one flow.
- **Failure-path hygiene**:
  - Never write a pass receipt before all prerequisite gates have succeeded.
  - Guard diagnostic/failure-receipt writes inside `except` blocks against `OSError`.
  - In GitHub Actions workflows, upload failure diagnostic receipts with `if: always()` on *every* job that can fail early (not only downstream jobs).

## 6. Real CI Parity & Verification Commands
Before reporting ready:
1. Run locally:
   - `uv run ruff check .`
   - `uv run --with mypy mypy`
   - `uv run pytest tests/test_architecture_boundaries.py -v`
   - Full `uv run pytest` (including real temp Git repo / SQLite / adversarial tests)
   - `uv lock --check`
2. **Verify CI actually runs your new tests**: inspect `.github/workflows/*.yml` `paths:` triggers and `pytest` commands to confirm every new or edited test file is executed by PR CI (not skipped by path filters or hardcoded test filenames).
3. Report exact verification evidence (commands run, pass counts, and any pre-existing unrelated skips).
