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
