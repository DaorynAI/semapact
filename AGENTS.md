# SemaPact Agent Guidelines

- Change-driven, not CRUD: do not overwrite governed main contracts from interfaces; reuse `OpenDataContractStandard` as the sole contract model.
- One authority per rule: domain policy lives in its owning domain package (`lifecycle/`, `governance/`, `contractops/`, `deployment/`, `reconciliation/`); `application/services/` stays thin and reusable result DTOs live in `application/models/`.
- Fail closed on incomplete evidence/authorization; exact immutable artifacts cross side-effect boundaries; PUBLISH approval is not DEPLOY authority; execution success is not convergence proof.
- Run `ruff check .` and `pytest` to verify architecture boundaries and behavior.
