# SemaPact Agent Guidelines

- Change-driven, not CRUD: do not overwrite governed main contracts from interfaces; reuse `OpenDataContractStandard` as the sole contract model.
- One authority per rule: domain policy lives in its owning domain package (`lifecycle/`, `governance/`, `contractops/`, `deployment/`, `reconciliation/`); `application/services/` stays thin and reusable result DTOs live in `application/models/`.
- Fail closed on incomplete evidence/authorization; exact immutable artifacts cross side-effect boundaries; PUBLISH approval is not DEPLOY authority; execution success is not convergence proof.
- TDD Red-Green: write failing tests reproducing the requirement or bug first, then implement the minimal change to pass, then refactor while green. Red tests must cover:
  - Fail-closed boundaries: invalid/unknown enum or severity values, malformed/non-UTF-8 inputs, zero-match globs/empty targets, and deletion/bypass attempts.
  - Isolation & purity: cross-plugin/caller mutation isolation (deep copies) and no side effects on read-only paths.
  - Determinism & budgets: sorted discovery/output order, idempotent registration/discovery, and $O(1)$/$O(\text{changes})$ call budgets (e.g., `merge-base`, no per-file `rev-parse`).
  - Single authority & DRY: add/verify AST guardrails in `tests/test_architecture_boundaries.py` rather than duplicating parsing, normalization, or severity logic.
- Run `ruff check .` and `pytest` to verify architecture boundaries and behavior.

## Hard Engineering Invariants

- **Fail-Closed & Null/Empty Edge Cases**: Never swallow `Exception` into `0`/`None`/`True`/`[]` in governance, verification, or loader paths; explicitly test all-NULL SQL aggregates, empty check lists, unsigned/stale snapshots, and partial rule execution.
- **Cross-Module Identity & Anti-Replay**: Every new check, workflow step, run state, receipt, or CLI input must bind and verify `contract_id`, `revision_ref`, artifact SHA-256 digests, and `data_slice`/`run_id`; repo-relative path inputs require strict allowlist validation + pinned Git materialization.
- **Closed Enums & Release/State Boundaries**: Use closed domain enums (`GovernanceOperation`, `CheckOutcome`, `TerminalState`, etc.) instead of bare `str` for governed fields, with exhaustive mapping in `semapact/interfaces/outcomes.py`. Non-success edges (`on_fail`/`on_block`/`on_timeout`/`on_cancel`) must NEVER target `COMPLETED`; candidate Test staging (`DEPLOY`) must NEVER mix formal `PUBLISH` approval; `contract.status` is always governed.
- **Hostile-Worktree Subprocess & Driver Hygiene**: All `subprocess` calls require explicit `timeout=`; Git calls require sanitized `env` (strip `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`/`GIT_COMMON_DIR`/`GIT_OBJECT_DIRECTORY`/`GIT_ALTERNATE_OBJECT_DIRECTORIES`, set `GIT_TERMINAL_PROMPT=0`), fully-qualified `refs/...`, and `git cat-file -t/-s/blob` with byte size caps; reuse DB connections and cancel remote SQL queries on timeout.
- **Single-Authority Redaction & Failure-Path Artifacts**: Route all errors, pointers, and receipts through `semapact.verification.redaction`; never emit pass receipts before prerequisite gates succeed; guard diagnostic writes against `OSError`.
- **CI Execution Parity & Pre-PR Self-Review**: Before opening/updating a PR, run the checklist in `.agents/skills/semapact-pr-self-review/SKILL.md` and confirm PR CI actually executes all added/modified test files.
