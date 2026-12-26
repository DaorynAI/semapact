"""Unified CLI adapter for `semapact check list` and `semapact check run`.

Executes standalone single checks or tiered workflow check batches through the
exact same `build_builtin_check_registry` + `VerificationService` +
`TieredCheckExecutor` path.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import ValidationError as PydanticValidationError

from semapact.application.models.release import ReleaseBundle
from semapact.application.models.verification import BuiltinCheckInputs
from semapact.application.services.builtin_checks import build_builtin_check_registry
from semapact.application.services.verification import VerificationService
from semapact.approval import ApprovalRecord
from semapact.contractops import ContractRelease
from semapact.core.loader import ContractLoader
from semapact.exceptions import ValidationError
from semapact.governance import (
    ProdDeploymentEvidence,
    select_latest_contract_release,
)
from semapact.history.operational_registry import create_operational_check_history_store
from semapact.interfaces.outcomes import ProcessOutcome, outcome_from_check_batch
from semapact.reconciliation import (
    RuntimeDriftStatus,
    SystemColumnExclusionPolicy,
    SystemColumnRule,
)
from semapact.verification import (
    ArtifactDigestBinding,
    CheckExecutionBatch,
    CheckInputBinding,
    CheckTier,
    ControlTotalsContract,
    ControlTotalsMetricReader,
    ControlTotalSnapshot,
    DataContractDQConfig,
    load_control_totals_contract,
    load_control_totals_snapshot,
)


@dataclass(frozen=True, slots=True)
class CheckCommandResult:
    """Rendered CLI output plus its standardized semantic process outcome."""

    output: str
    outcome: ProcessOutcome


def run_check_list(args: argparse.Namespace) -> CheckCommandResult:
    """List all trusted built-in verification checks in deterministic tier order."""
    raw_tier = getattr(args, "tier", None)
    tier_filter: CheckTier | None = None
    if raw_tier:
        try:
            tier_filter = CheckTier(str(raw_tier).strip())
        except ValueError as exc:
            raise ValidationError(f"Unsupported check tier: {raw_tier!r}") from exc

    registry = build_builtin_check_registry()
    specs = registry.list_checks(tier=tier_filter)

    output_format = str(getattr(args, "output", "text") or "text")
    if output_format == "json":
        payload = {
            "checks": [
                {
                    "check_id": spec.check_id,
                    "tier": spec.tier.value,
                    "trust_source": spec.trust_source.value,
                    "hard_gate": spec.hard_gate,
                    "description": spec.description,
                }
                for spec in specs
            ]
        }
        rendered = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True)
    else:
        lines = ["Built-in verification checks:"]
        for spec in specs:
            lines.append(
                f"  - {spec.check_id} [{spec.tier.value}] ({spec.trust_source.value}) - {spec.description}"
            )
        rendered = "\n".join(lines)

    return CheckCommandResult(output=rendered, outcome=ProcessOutcome.SUCCESS)


@dataclass(frozen=True, slots=True)
class _LoadedCheckArtifacts:
    """Loaded contract, release, approval, and control-totals inputs for one CLI check run."""

    candidate_path: str | None
    candidate_contract: Any
    base_path: str | None
    base_contract: Any
    main_contract: Any
    bundle: ReleaseBundle | None
    approval: ApprovalRecord | None
    approval_repo: Any
    control_totals_path: str | None
    control_totals_contract: ControlTotalsContract | None
    control_totals_snapshot_path: str | None
    control_totals_snapshot: ControlTotalSnapshot | None


def _parse_requested_checks(
    args: argparse.Namespace,
) -> tuple[bool, tuple[str, ...] | None]:
    requested_checks = tuple(getattr(args, "check", None) or ())
    run_all = bool(getattr(args, "all", False))
    if run_all and requested_checks:
        raise ValidationError("--all is mutually exclusive with --check")
    if not run_all and not requested_checks:
        raise ValidationError("Specify at least one --check <id> or pass --all")
    return run_all, (None if run_all else requested_checks)


def _load_check_artifacts(
    args: argparse.Namespace,
    *,
    loader: ContractLoader,
    run_all: bool,
    check_ids: tuple[str, ...] | None,
) -> _LoadedCheckArtifacts:
    candidate_path = getattr(args, "candidate", None)
    base_path = getattr(args, "base", None)
    main_base_path = getattr(args, "main_base", None)

    bundle = (
        _load_json_model(args.bundle, ReleaseBundle)
        if getattr(args, "bundle", None)
        else None
    )
    approval = (
        _load_json_model(args.approval, ApprovalRecord)
        if getattr(args, "approval", None)
        else None
    )
    control_totals_path = getattr(args, "control_totals", None)
    control_totals_snapshot_path = getattr(args, "control_totals_snapshot", None)

    explicit_contract_id = getattr(args, "contract_id", None)
    includes_odcs_lint = run_all or (check_ids is not None and "odcs.lint" in check_ids)
    includes_source_recon = run_all or (
        check_ids is not None and "source.recon" in check_ids
    )
    can_defer_candidate_load = includes_odcs_lint and (
        bool(str(explicit_contract_id or "").strip()) or bundle is not None
    )

    candidate_contract = None
    if candidate_path:
        try:
            candidate_contract = loader.load(candidate_path)
        except Exception:
            if not can_defer_candidate_load:
                raise
            # Defer malformed candidate load failure into L0_STATIC odcs.lint so
            # VerificationService emits structured JSON, persists history, and short-circuits L1/L2.
            candidate_contract = None

    has_other_contract_id_source = (
        bool(str(explicit_contract_id or "").strip())
        or (candidate_contract is not None and bool(str(candidate_contract.id or "").strip()))
        or bundle is not None
    )
    control_totals_contract, control_totals_snapshot = _load_source_recon_artifacts(
        control_totals_path=control_totals_path,
        control_totals_snapshot_path=control_totals_snapshot_path,
        includes_source_recon=includes_source_recon,
        has_other_contract_id_source=has_other_contract_id_source,
    )

    base_contract = loader.load(base_path) if base_path else None
    main_contract = loader.load(main_base_path) if main_base_path else None

    repository_root = getattr(args, "repository_root", None)
    approval_repo = None
    if repository_root:
        from semapact.platforms.git import GitWorkingTreeHistoryRepository

        approval_repo = GitWorkingTreeHistoryRepository(repository_root)

    return _LoadedCheckArtifacts(
        candidate_path=candidate_path,
        candidate_contract=candidate_contract,
        base_path=base_path,
        base_contract=base_contract,
        main_contract=main_contract,
        bundle=bundle,
        approval=approval,
        approval_repo=approval_repo,
        control_totals_path=control_totals_path,
        control_totals_contract=control_totals_contract,
        control_totals_snapshot_path=control_totals_snapshot_path,
        control_totals_snapshot=control_totals_snapshot,
    )


def _resolve_prior_prod_baseline(
    args: argparse.Namespace,
    *,
    contract_id: str,
    approval_repo: Any,
    run_all: bool,
    check_ids: tuple[str, ...] | None,
) -> tuple[ContractRelease | None, bool, str | None]:
    """Resolve prior Prod ContractRelease from explicit artifact or repo ledger."""
    prod_release_path = getattr(args, "prod_release", None)
    if prod_release_path:
        return _load_json_model(prod_release_path, ContractRelease), False, None
    if approval_repo is None or not (
        run_all or (check_ids is not None and "governance.dual_baseline" in check_ids)
    ):
        return None, False, None
    try:
        releases = approval_repo.list_contract_releases(contract_id)
        if releases:
            return select_latest_contract_release(releases), False, None
        return None, True, None
    except Exception as exc:
        return None, False, str(exc)


def _build_builtin_check_inputs(
    args: argparse.Namespace,
    *,
    artifacts: _LoadedCheckArtifacts,
    contract_id: str,
    run_all: bool,
    check_ids: tuple[str, ...] | None,
) -> BuiltinCheckInputs:
    prior_prod_release, prod_history_verified_empty, prod_baseline_error = (
        _resolve_prior_prod_baseline(
            args,
            contract_id=contract_id,
            approval_repo=artifacts.approval_repo,
            run_all=run_all,
            check_ids=check_ids,
        )
    )
    prod_deployment_evidence = _build_prod_deployment_evidence(
        args=args,
        prior_prod_release=prior_prod_release,
    )

    readiness_service = None
    readiness_platform = getattr(args, "platform", None)
    readiness_runtime_target = getattr(args, "runtime", None)
    if artifacts.candidate_contract is not None and (
        run_all or (check_ids is not None and "runtime.readiness" in check_ids)
    ):
        readiness_service, readiness_platform, readiness_runtime_target = (
            _build_readiness_service(
                args=args,
                candidate_contract=artifacts.candidate_contract,
            )
        )

    control_totals_reader: ControlTotalsMetricReader | None = None
    if run_all or (check_ids is not None and "source.recon" in check_ids):
        control_totals_reader = _build_control_totals_reader(args)

    return BuiltinCheckInputs(
        candidate_contract=artifacts.candidate_contract,
        candidate_contract_path=artifacts.candidate_path,
        base_contract=artifacts.base_contract,
        base_contract_path=artifacts.base_path,
        strict_block_on_review=bool(getattr(args, "strict_block_on_review", False)),
        main_contract=artifacts.main_contract,
        main_revision_ref=getattr(args, "main_revision_ref", None),
        prior_prod_release=prior_prod_release,
        prod_deployment_evidence=prod_deployment_evidence,
        initial_release=bool(getattr(args, "initial_release", False)),
        prod_history_verified_empty=prod_history_verified_empty,
        prod_baseline_error=prod_baseline_error,
        freshness_main_revision_ref=getattr(args, "freshness_main_revision_ref", None),
        freshness_prod_release_id=getattr(args, "freshness_prod_release_id", None),
        freshness_prod_revision_ref=getattr(args, "freshness_prod_revision_ref", None),
        release_bundle=artifacts.bundle,
        approval_record=artifacts.approval,
        approval_repository=artifacts.approval_repo,
        readiness_service=readiness_service,
        readiness_platform=readiness_platform,
        readiness_runtime_target=readiness_runtime_target,
        reconcile_server_name=getattr(args, "server", None),
        reconcile_fallback_platform=getattr(args, "platform", None),
        reconcile_fallback_runtime_target=getattr(args, "runtime", None),
        system_column_exclusions=_build_system_column_exclusions(
            tuple(getattr(args, "system_column", None) or ())
        ),
        dq_config=_build_dq_config(args),
        control_totals_contract=artifacts.control_totals_contract,
        control_totals_contract_path=artifacts.control_totals_path,
        control_totals_snapshot=artifacts.control_totals_snapshot,
        control_totals_snapshot_path=artifacts.control_totals_snapshot_path,
        control_totals_reader=control_totals_reader,
        source_recon_mandatory=bool(getattr(args, "source_recon_mandatory", False)),
    )


def _build_check_input_binding(
    args: argparse.Namespace,
    *,
    contract_id: str,
    artifacts: _LoadedCheckArtifacts,
) -> CheckInputBinding:
    candidate_rev = getattr(args, "candidate_revision_ref", None) or (
        artifacts.bundle.release_snapshot.release_revision_ref
        if artifacts.bundle is not None
        else None
    )
    if not candidate_rev or not str(candidate_rev).strip():
        raise ValidationError("--candidate-revision-ref is required")

    companion_digests = _build_companion_digests(
        control_totals_path=artifacts.control_totals_path,
        control_totals_snapshot_path=artifacts.control_totals_snapshot_path,
    )
    return CheckInputBinding(
        contract_id=contract_id,
        candidate_revision_ref=str(candidate_rev).strip(),
        base_revision_ref=getattr(args, "base_revision_ref", None)
        or getattr(args, "main_revision_ref", None),
        companion_artifact_digests=companion_digests,
        environment=getattr(args, "environment", None),
        runtime_run_id=getattr(args, "runtime_run_id", None),
        data_slice=getattr(args, "data_slice", None),
    )


def run_check_run(args: argparse.Namespace) -> CheckCommandResult:
    """Execute one or more built-in independent checks through VerificationService."""
    run_all, check_ids = _parse_requested_checks(args)
    loader = ContractLoader(
        runtime_context=getattr(args, "runtime_context", "auto") or "auto"
    )
    artifacts = _load_check_artifacts(
        args,
        loader=loader,
        run_all=run_all,
        check_ids=check_ids,
    )
    contract_id = _resolve_contract_id(
        explicit=getattr(args, "contract_id", None),
        candidate_contract=artifacts.candidate_contract,
        bundle=artifacts.bundle,
        control_totals_contract=artifacts.control_totals_contract,
    )
    inputs = _build_builtin_check_inputs(
        args,
        artifacts=artifacts,
        contract_id=contract_id,
        run_all=run_all,
        check_ids=check_ids,
    )
    binding = _build_check_input_binding(
        args,
        contract_id=contract_id,
        artifacts=artifacts,
    )

    history_store = create_operational_check_history_store(
        getattr(args, "operational_history", None)
    )
    registry = build_builtin_check_registry(inputs, contract_loader=loader)
    report = VerificationService(
        registry=registry,
        history_store=history_store,
    ).evaluate(
        input_bindings=binding,
        check_ids=check_ids,
        run_id=getattr(args, "run_id", None),
    )

    output_format = str(getattr(args, "output", "text") or "text")
    rendered = (
        _render_batch_json(report.batch, report.persisted_record_ids)
        if output_format == "json"
        else _render_batch_text(report.batch)
    )
    return CheckCommandResult(
        output=rendered,
        outcome=outcome_from_check_batch(report.batch),
    )


def _load_source_recon_artifacts(
    *,
    control_totals_path: str | None,
    control_totals_snapshot_path: str | None,
    includes_source_recon: bool,
    has_other_contract_id_source: bool,
) -> tuple[ControlTotalsContract | None, ControlTotalSnapshot | None]:
    """Load optional control-totals artifacts, deferring parse errors into source.recon when possible."""
    contract: ControlTotalsContract | None = None
    if control_totals_path and (includes_source_recon or not has_other_contract_id_source):
        try:
            contract = load_control_totals_contract(control_totals_path)
        except Exception:
            if not (includes_source_recon and has_other_contract_id_source):
                raise
            contract = None

    snapshot: ControlTotalSnapshot | None = None
    if control_totals_snapshot_path and includes_source_recon:
        try:
            snapshot = load_control_totals_snapshot(control_totals_snapshot_path)
        except Exception:
            if not (has_other_contract_id_source or contract is not None):
                raise
            snapshot = None

    return contract, snapshot


def _resolve_contract_id(
    *,
    explicit: str | None,
    candidate_contract: Any,
    bundle: ReleaseBundle | None,
    control_totals_contract: ControlTotalsContract | None = None,
) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    if candidate_contract is not None and str(candidate_contract.id or "").strip():
        return str(candidate_contract.id).strip()
    if bundle is not None:
        return bundle.decision.contract_id
    if control_totals_contract is not None:
        return control_totals_contract.contract_id
    raise ValidationError(
        "Unable to resolve contract_id; provide --candidate, --bundle, --control-totals, or --contract-id"
    )


def _build_control_totals_reader(
    args: argparse.Namespace,
) -> ControlTotalsMetricReader | None:
    duckdb_path = getattr(args, "duckdb_path", None)
    platform = str(getattr(args, "platform", None) or "").strip().casefold()
    warehouse_id = str(getattr(args, "warehouse_id", None) or "").strip()
    has_databricks_driver = platform == "databricks" and bool(warehouse_id)

    if duckdb_path and has_databricks_driver:
        raise ValidationError(
            "--duckdb-path and Databricks (--platform databricks --warehouse-id) "
            "are mutually exclusive drivers for source.recon"
        )

    if duckdb_path:
        from semapact.platforms.duckdb.control_totals import DuckDBControlTotalsReader

        return DuckDBControlTotalsReader(duckdb_path=duckdb_path)

    if has_databricks_driver:
        from semapact.platforms.databricks.configuration import (
            create_configured_databricks_workspace_client,
        )
        from semapact.platforms.databricks.control_totals import (
            DatabricksControlTotalsReader,
        )

        return DatabricksControlTotalsReader(
            warehouse_id=warehouse_id,
            client=create_configured_databricks_workspace_client(),
        )
    return None


def _build_companion_digests(
    *,
    control_totals_path: str | None,
    control_totals_snapshot_path: str | None,
) -> tuple[ArtifactDigestBinding, ...]:
    bindings: list[ArtifactDigestBinding] = []
    for label, raw_path in (
        ("control_totals", control_totals_path),
        ("control_totals_snapshot", control_totals_snapshot_path),
    ):
        if not raw_path:
            continue
        file_path = Path(raw_path)
        if not file_path.is_file():
            continue
        digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
        bindings.append(
            ArtifactDigestBinding(
                path=f"{label}/{file_path.name}",
                sha256=f"sha256:{digest}",
            )
        )
    return tuple(bindings)


def _load_json_model(path: str, model_type: type[Any]) -> Any:
    try:
        return model_type.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, PydanticValidationError) as exc:
        raise ValidationError(
            f"Invalid {model_type.__name__} artifact '{path}': {exc}"
        ) from exc


def _build_prod_deployment_evidence(
    *,
    args: argparse.Namespace,
    prior_prod_release: ContractRelease | None,
) -> ProdDeploymentEvidence | None:
    deploy_status_raw = getattr(args, "prod_deployment_status", None)
    recon_status_raw = getattr(args, "prod_reconciliation_status", None)
    runtime_release_id = getattr(args, "prod_runtime_release_id", None)
    deployed_release_id = getattr(args, "prod_deployed_release_id", None)

    if not any((deploy_status_raw, recon_status_raw, runtime_release_id, deployed_release_id)):
        return None

    release_id = deployed_release_id or (
        prior_prod_release.contract_release_id if prior_prod_release is not None else None
    )
    if not release_id:
        raise ValidationError(
            "Prod deployment evidence requires --prod-release or --prod-deployed-release-id"
        )

    deploy_status = str(deploy_status_raw or "").strip().upper()
    if deploy_status not in {"SUCCEEDED", "FAILED"}:
        raise ValidationError(
            f"Invalid --prod-deployment-status {deploy_status_raw!r}; expected SUCCEEDED or FAILED"
        )

    recon_status: RuntimeDriftStatus | None = None
    if recon_status_raw:
        try:
            recon_status = RuntimeDriftStatus(str(recon_status_raw).strip().upper())
        except ValueError as exc:
            raise ValidationError(
                f"Invalid --prod-reconciliation-status {recon_status_raw!r}"
            ) from exc

    return ProdDeploymentEvidence(
        release_id=release_id,
        deployment_status=cast(Literal["SUCCEEDED", "FAILED"], deploy_status),
        reconciliation_status=recon_status,
        runtime_release_id=runtime_release_id,
    )


def _build_readiness_service(
    *,
    args: argparse.Namespace,
    candidate_contract: Any,
) -> tuple[Any, str, str]:
    from semapact.application.services.readiness import ReadinessService
    from semapact.platforms.git.readiness import GitWorkingTreeReadinessProbe
    from semapact.platforms.runtime_registry import (
        create_runtime_readiness_probe,
        resolve_runtime_location,
    )

    location = resolve_runtime_location(
        candidate_contract,
        server_name=getattr(args, "server", None),
        fallback_platform=getattr(args, "platform", None),
        fallback_runtime_target=getattr(args, "runtime", None),
    )
    execution_config = None
    if location.platform == "databricks":
        from semapact.platforms.databricks.deployment import (
            DatabricksDeploymentExecutionConfig,
        )

        execution_config = DatabricksDeploymentExecutionConfig(
            warehouse_id=getattr(args, "warehouse_id", None),
        )
    runtime_probe = create_runtime_readiness_probe(
        location.platform,
        runtime_target=location.runtime_target,
        contract_server=location.contract_server,
        execution_config=execution_config,
    )
    repo_root = getattr(args, "repository_root", None) or "."
    service = ReadinessService(
        (runtime_probe, GitWorkingTreeReadinessProbe(repo_root))
    )
    return service, location.platform, location.runtime_target


def _build_system_column_exclusions(
    columns: tuple[str, ...],
) -> SystemColumnExclusionPolicy | None:
    if not columns:
        return None
    try:
        rules = tuple(
            SystemColumnRule(column_name=col, reason="CLI explicit system column")
            for col in columns
        )
        return SystemColumnExclusionPolicy(source="explicit_caller", rules=rules)
    except PydanticValidationError as exc:
        raise ValidationError(f"Invalid --system-column value: {exc}") from exc


def _build_dq_config(args: argparse.Namespace) -> DataContractDQConfig:
    raw_filters = tuple(getattr(args, "dq_filter", None) or ())
    parsed_filters: dict[str, str] = {}
    for entry in raw_filters:
        if "=" not in str(entry):
            raise ValidationError(
                f"Invalid --dq-filter {entry!r}; expected '<model>=<predicate>'"
            )
        model_name, predicate = str(entry).split("=", 1)
        model_name = model_name.strip()
        predicate = predicate.strip()
        if not model_name or not predicate:
            raise ValidationError(
                f"Invalid --dq-filter {entry!r}; model and predicate must be non-empty"
            )
        parsed_filters[model_name] = predicate

    return DataContractDQConfig(
        server=getattr(args, "server", None),
        schema_name=getattr(args, "dq_schema", None) or "all",
        filters=parsed_filters or None,
        filter_expr=getattr(args, "dq_filter_expr", None),
        data_slice=getattr(args, "data_slice", None),
        quality_ids=tuple(getattr(args, "dq_quality_id", None) or ()),
    )


def _render_batch_json(
    batch: CheckExecutionBatch,
    persisted_record_ids: tuple[str, ...] | None,
) -> str:
    payload = batch.model_dump(mode="json")
    payload["persisted_record_ids"] = (
        list(persisted_record_ids) if persisted_record_ids is not None else None
    )
    return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True)


def _render_batch_text(batch: CheckExecutionBatch) -> str:
    lines = [
        f"Overall outcome: {batch.overall_outcome.value}",
        f"Evaluation ID: {batch.evaluation_id}",
    ]
    if batch.short_circuited_at_tier is not None:
        lines.append(f"Short-circuited at tier: {batch.short_circuited_at_tier.value}")
    lines.append("Checks:")
    for result in batch.results:
        lines.append(
            f"  [{result.outcome.value}] {result.check_id} "
            f"({result.tier.value}, {result.failure_class.value}) - "
            f"{result.feedback_summary.summary}"
        )
        for ptr in result.feedback_summary.pointers:
            rule_part = f" [{ptr.rule_id}]" if ptr.rule_id else ""
            lines.append(f"      - {ptr.location}{rule_part}: {ptr.hint}")
    return "\n".join(lines)
