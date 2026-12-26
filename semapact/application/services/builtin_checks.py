"""Built-in independent verification check suite registered via CheckRegistry.

Composes authoritative SemaPact primitives across strict cost tiers:
- L0_STATIC: odcs.lint, governance.policy (with Anti-Reward-Hacking guardrails),
  governance.dual_baseline, governance.approval
- L1_LOCAL_EXEC: runtime.readiness, source.recon
- L2_CLOUD_RUNTIME: dq.datacontract, runtime.reconcile
"""

from __future__ import annotations

from typing import Any

from open_data_contract_standard.model import OpenDataContractStandard

from semapact.application.models.verification import BuiltinCheckInputs
from semapact.application.services.governance import GovernanceService
from semapact.application.services.reconciliation import ReconciliationService
from semapact.application.services.release_approval import ReleaseApprovalResolver
from semapact.approval.evidence import project_review_authorization_evidence
from semapact.contractops import authorize_contract_operation
from semapact.core.loader import ContractLoader
from semapact.core.validator import ContractValidator
from semapact.governance import (
    DecisionResult,
    GovernanceOperation,
    evaluate_dual_baseline,
    verify_dual_baseline_freshness,
)
from semapact.reconciliation import RuntimeDriftStatus
from semapact.verification import (
    CheckExecutionContext,
    CheckFailureClass,
    CheckOutcome,
    CheckRegistry,
    CheckSpec,
    CheckTier,
    CheckTrustSource,
    FeedbackPointer,
    RawCheckOutcome,
    evaluate_control_totals,
    execute_datacontract_dq_check,
    load_control_totals_contract,
    load_control_totals_snapshot,
)

# Deterministic tier-ordered canonical built-in check identifiers.
BUILTIN_CHECK_IDS: tuple[str, ...] = (
    "governance.approval",
    "governance.dual_baseline",
    "governance.policy",
    "odcs.lint",
    "runtime.readiness",
    "source.recon",
    "dq.datacontract",
    "runtime.reconcile",
)


def build_builtin_check_registry(
    inputs: BuiltinCheckInputs | None = None,
    *,
    contract_loader: ContractLoader | None = None,
    contract_validator: ContractValidator | None = None,
    governance_service: GovernanceService | None = None,
) -> CheckRegistry:
    """Create a CheckRegistry populated with all trusted BUILTIN checks."""
    loader = contract_loader or ContractLoader()
    validator = contract_validator or ContractValidator()
    gov_service = governance_service or GovernanceService()
    default_inputs = inputs or BuiltinCheckInputs()

    def _resolve_inputs(ctx: CheckExecutionContext) -> BuiltinCheckInputs:
        override = ctx.metadata.get("builtin_inputs")
        if isinstance(override, BuiltinCheckInputs):
            return override
        return default_inputs

    def _load_candidate(resolved: BuiltinCheckInputs) -> OpenDataContractStandard | None:
        if resolved.candidate_contract is not None:
            return resolved.candidate_contract.model_copy(deep=True)
        if resolved.candidate_contract_path:
            return loader.load(resolved.candidate_contract_path)
        return None

    def _load_base(resolved: BuiltinCheckInputs) -> OpenDataContractStandard | None:
        if resolved.base_contract is not None:
            return resolved.base_contract.model_copy(deep=True)
        if resolved.base_contract_path:
            return loader.load(resolved.base_contract_path)
        return None

    def _handle_odcs_lint(ctx: CheckExecutionContext) -> RawCheckOutcome:
        resolved = _resolve_inputs(ctx)
        try:
            contract = _load_candidate(resolved)
        except Exception as exc:
            return RawCheckOutcome(
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.SCHEMA_SYNTAX,
                summary=f"Failed to load ODCS contract for lint: {exc}",
                pointers=(
                    FeedbackPointer(
                        location=resolved.candidate_contract_path or "contract",
                        rule_id="ODCS_LOAD_FAILED",
                        hint=str(exc) or "Unable to parse ODCS YAML",
                    ),
                ),
                reason_codes=("ODCS_LOAD_FAILED",),
                evidence={"contract_path": resolved.candidate_contract_path},
            )

        if contract is None:
            return RawCheckOutcome(
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.SCHEMA_SYNTAX,
                summary="Missing candidate ODCS contract input for odcs.lint.",
                reason_codes=("CANDIDATE_CONTRACT_MISSING",),
            )

        report = validator.validate(
            contract,
            path=resolved.candidate_contract_path,
        )
        errors = [issue for issue in report.issues if issue.is_error]
        warnings = [issue for issue in report.issues if issue.is_warning]
        if not report.valid or errors:
            pointers = tuple(
                FeedbackPointer(
                    location=issue.path or "contract",
                    rule_id="ODCS_LINT_ERROR",
                    hint=issue.message or "Validation error",
                )
                for issue in errors
            )
            return RawCheckOutcome(
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.SCHEMA_SYNTAX,
                summary=f"ODCS lint failed with {len(errors)} error(s) and {len(warnings)} warning(s).",
                pointers=pointers,
                reason_codes=("ODCS_LINT_FAILED",),
                evidence={
                    "error_count": len(errors),
                    "warning_count": len(warnings),
                    "contract_id": str(contract.id or ""),
                },
            )

        return RawCheckOutcome(
            outcome=CheckOutcome.PASS,
            failure_class=CheckFailureClass.NONE,
            summary=f"ODCS lint passed ({len(warnings)} warning(s)).",
            evidence={
                "error_count": 0,
                "warning_count": len(warnings),
                "contract_id": str(contract.id or ""),
            },
        )

    def _handle_governance_policy(ctx: CheckExecutionContext) -> RawCheckOutcome:
        resolved = _resolve_inputs(ctx)
        base = _load_base(resolved)
        candidate = _load_candidate(resolved)
        if base is None or candidate is None:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="governance.policy requires both base and candidate contracts.",
                reason_codes=("GOVERNANCE_INPUT_MISSING",),
            )

        decision = gov_service.evaluate(
            base,
            candidate,
            upstream_enum_evidence=resolved.upstream_enum_evidence,
        )

        # Single authority: lifecycle/policy.py owns non_weakening_violation classification.
        if decision.policy.non_weakening_violation:
            violation_reasons = list(decision.policy.violations) or list(decision.reasons)
            pointers = tuple(
                FeedbackPointer(
                    location=r.path or "contract",
                    rule_id=r.code.value,
                    hint=r.message or "Non-weakening policy violation",
                )
                for r in violation_reasons
            )
            reason_codes = tuple(
                sorted({r.code.value for r in violation_reasons})
                or ["NON_WEAKENING_VIOLATION"]
            )
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.NON_WEAKENING_VIOLATION,
                summary=(
                    "Anti-Reward-Hacking guardrail blocked weakening contract mutation "
                    f"({', '.join(reason_codes)})."
                ),
                pointers=pointers,
                reason_codes=reason_codes,
                evidence={
                    "decision_id": decision.decision_id,
                    "governance_decision": decision.decision.value,
                    "non_weakening_violation": True,
                    "breaking": decision.breaking,
                    "required_version_bump": decision.required_version_bump,
                },
            )

        if decision.decision is DecisionResult.BLOCK:
            pointers = tuple(
                FeedbackPointer(
                    location=r.path or "contract",
                    rule_id=r.code.value,
                    hint=r.message or "Governance policy blocked",
                )
                for r in decision.reasons
            )
            reason_codes = tuple(sorted({r.code.value for r in decision.reasons}))
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary=f"Governance policy blocked contract change ({', '.join(reason_codes)}).",
                pointers=pointers,
                reason_codes=reason_codes or ("GOVERNANCE_BLOCKED",),
                evidence={
                    "decision_id": decision.decision_id,
                    "governance_decision": decision.decision.value,
                    "non_weakening_violation": False,
                    "breaking": decision.breaking,
                    "required_version_bump": decision.required_version_bump,
                },
            )

        if decision.decision is DecisionResult.REVIEW and resolved.strict_block_on_review:
            pointers = tuple(
                FeedbackPointer(
                    location=r.path or "contract",
                    rule_id=r.code.value,
                    hint=r.message or "Governance review required",
                )
                for r in decision.reasons
            )
            reason_codes = tuple(sorted({r.code.value for r in decision.reasons}))
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="Governance policy requires human REVIEW (strict_block_on_review enabled).",
                pointers=pointers,
                reason_codes=reason_codes or ("GOVERNANCE_REVIEW_REQUIRED",),
                evidence={
                    "decision_id": decision.decision_id,
                    "governance_decision": decision.decision.value,
                    "review_required": True,
                    "non_weakening_violation": False,
                    "breaking": decision.breaking,
                    "required_version_bump": decision.required_version_bump,
                },
            )

        return RawCheckOutcome(
            outcome=CheckOutcome.PASS,
            failure_class=CheckFailureClass.NONE,
            summary=(
                f"Governance policy check passed (decision={decision.decision.value}, "
                f"bump={decision.required_version_bump})."
            ),
            evidence={
                "decision_id": decision.decision_id,
                "governance_decision": decision.decision.value,
                "review_required": decision.decision is DecisionResult.REVIEW,
                "non_weakening_violation": False,
                "breaking": decision.breaking,
                "required_version_bump": decision.required_version_bump,
            },
        )

    def _handle_governance_dual_baseline(ctx: CheckExecutionContext) -> RawCheckOutcome:
        resolved = _resolve_inputs(ctx)
        candidate = _load_candidate(resolved)
        if candidate is None:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="governance.dual_baseline requires a candidate contract.",
                reason_codes=("CANDIDATE_CONTRACT_MISSING",),
            )

        main_contract = (
            resolved.main_contract.model_copy(deep=True)
            if resolved.main_contract is not None
            else _load_base(resolved)
        )
        main_revision_ref = resolved.main_revision_ref or ctx.input_bindings.base_revision_ref

        assessment = evaluate_dual_baseline(
            candidate_contract=candidate,
            candidate_revision_ref=ctx.input_bindings.candidate_revision_ref,
            main_contract=main_contract,
            main_revision_ref=main_revision_ref,
            prior_prod_release=resolved.prior_prod_release,
            prod_deployment_evidence=resolved.prod_deployment_evidence,
            initial_release=resolved.initial_release,
            prod_history_verified_empty=resolved.prod_history_verified_empty,
            prod_baseline_error=resolved.prod_baseline_error,
            require_prod_convergence=resolved.require_prod_convergence,
            upstream_enum_evidence=resolved.upstream_enum_evidence,
        )

        freshness = None
        if (
            resolved.freshness_main_revision_ref is not None
            or resolved.freshness_prod_release_id is not None
            or resolved.freshness_prod_revision_ref is not None
        ):
            freshness = verify_dual_baseline_freshness(
                assessment,
                current_main_revision_ref=resolved.freshness_main_revision_ref,
                current_prod_release_id=resolved.freshness_prod_release_id,
                current_prod_revision_ref=resolved.freshness_prod_revision_ref,
            )

        evidence: dict[str, Any] = {
            "assessment_id": assessment.assessment_id,
            "contract_id": assessment.contract_id,
            "candidate_revision_ref": assessment.candidate_revision_ref,
            "is_first_release": assessment.is_first_release,
            "governance_decision": assessment.decision.value,
            "non_weakening_violation": assessment.non_weakening_violation,
            "main_revision_ref": (
                assessment.main_baseline.revision_ref if assessment.main_baseline else None
            ),
            "main_decision": (
                assessment.main_baseline.decision.decision.value
                if assessment.main_baseline
                else None
            ),
            "prod_release_id": (
                assessment.prod_baseline.release_id if assessment.prod_baseline else None
            ),
            "prod_revision_ref": (
                assessment.prod_baseline.revision_ref if assessment.prod_baseline else None
            ),
            "prod_decision": (
                assessment.prod_baseline.decision.decision.value
                if assessment.prod_baseline
                else None
            ),
            "freshness_verified": freshness.fresh if freshness is not None else None,
        }

        combined_issues = list(assessment.issues)
        if freshness is not None and not freshness.fresh:
            combined_issues.extend(freshness.issues)

        if assessment.non_weakening_violation:
            pointers: list[FeedbackPointer] = []
            codes: set[str] = set()
            for baseline_rec in (assessment.main_baseline, assessment.prod_baseline):
                if baseline_rec is None:
                    continue
                for r in baseline_rec.decision.policy.violations:
                    codes.add(r.code.value)
                    pointers.append(
                        FeedbackPointer(
                            location=r.path or baseline_rec.baseline_kind.value,
                            rule_id=r.code.value,
                            hint=r.message or "Non-weakening violation",
                        )
                    )
            for issue in combined_issues:
                codes.add(issue.code.value)
                pointers.append(
                    FeedbackPointer(
                        location=issue.baseline.value if issue.baseline else "dual_baseline",
                        rule_id=issue.code.value,
                        hint=issue.message,
                    )
                )
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.NON_WEAKENING_VIOLATION,
                summary="Dual-baseline governance blocked a non-weakening violation.",
                pointers=tuple(pointers),
                reason_codes=tuple(sorted(codes)) or ("NON_WEAKENING_VIOLATION",),
                evidence=evidence,
            )

        if combined_issues or assessment.decision is DecisionResult.BLOCK:
            block_pointers: list[FeedbackPointer] = [
                FeedbackPointer(
                    location=issue.baseline.value if issue.baseline else "dual_baseline",
                    rule_id=issue.code.value,
                    hint=issue.message,
                )
                for issue in combined_issues
            ]
            block_codes: set[str] = {issue.code.value for issue in combined_issues}
            for baseline_rec in (assessment.main_baseline, assessment.prod_baseline):
                if (
                    baseline_rec is None
                    or baseline_rec.decision.decision is not DecisionResult.BLOCK
                ):
                    continue
                concrete_reasons = [
                    r
                    for r in baseline_rec.decision.reasons
                    if r.severity.value != "INFO"
                ] or list(baseline_rec.decision.reasons)
                for r in concrete_reasons:
                    block_codes.add(r.code.value)
                    block_pointers.append(
                        FeedbackPointer(
                            location=r.path or baseline_rec.baseline_kind.value,
                            rule_id=r.code.value,
                            hint=r.message or "Baseline governance decision BLOCK",
                        )
                    )
            sorted_block_codes = tuple(sorted(block_codes))
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary=(
                    "Dual-baseline governance blocked: "
                    + (
                        ", ".join(sorted_block_codes)
                        if sorted_block_codes
                        else "baseline BLOCK decision"
                    )
                ),
                pointers=tuple(block_pointers),
                reason_codes=sorted_block_codes or ("DUAL_BASELINE_BLOCKED",),
                evidence=evidence,
            )

        if assessment.decision is DecisionResult.REVIEW and resolved.strict_block_on_review:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="Dual-baseline governance requires REVIEW (strict_block_on_review enabled).",
                reason_codes=("DUAL_BASELINE_REVIEW_REQUIRED",),
                evidence=evidence,
            )

        return RawCheckOutcome(
            outcome=CheckOutcome.PASS,
            failure_class=CheckFailureClass.NONE,
            summary=(
                f"Dual-baseline governance passed (decision={assessment.decision.value}, "
                f"first_release={assessment.is_first_release})."
            ),
            evidence=evidence,
        )

    def _handle_governance_approval(ctx: CheckExecutionContext) -> RawCheckOutcome:
        resolved = _resolve_inputs(ctx)
        bundle = resolved.release_bundle
        if bundle is None:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="governance.approval requires an immutable ReleaseBundle.",
                reason_codes=("APPROVAL_BUNDLE_MISSING",),
            )

        base_evidence: dict[str, Any] = {
            "bundle_digest": bundle.bundle_digest,
            "release_snapshot_id": bundle.release_snapshot.release_snapshot_id,
            "decision": bundle.decision.decision.value,
            "contract_id": bundle.decision.contract_id,
            "selected_version": bundle.version_resolution.selected_version,
            "bundle_base_revision_ref": bundle.change_set.base_revision_ref,
            "bundle_candidate_revision_ref": bundle.release_snapshot.release_revision_ref,
        }

        # Enforce exact binding between ReleaseBundle and CheckInputBinding (prevent cross-revision replay)
        binding_mismatches: list[FeedbackPointer] = []
        if bundle.decision.contract_id != ctx.input_bindings.contract_id:
            binding_mismatches.append(
                FeedbackPointer(
                    location="input_bindings.contract_id",
                    rule_id="APPROVAL_BINDING_MISMATCH",
                    hint=(
                        f"ReleaseBundle contract_id '{bundle.decision.contract_id}' does not match "
                        f"check binding '{ctx.input_bindings.contract_id}'."
                    ),
                )
            )
        if bundle.release_snapshot.release_revision_ref != ctx.input_bindings.candidate_revision_ref:
            binding_mismatches.append(
                FeedbackPointer(
                    location="input_bindings.candidate_revision_ref",
                    rule_id="APPROVAL_BINDING_MISMATCH",
                    hint=(
                        f"ReleaseBundle release_revision_ref '{bundle.release_snapshot.release_revision_ref}' "
                        f"does not match check binding '{ctx.input_bindings.candidate_revision_ref}'."
                    ),
                )
            )
        if (
            ctx.input_bindings.base_revision_ref is not None
            and bundle.change_set.base_revision_ref != ctx.input_bindings.base_revision_ref
        ):
            binding_mismatches.append(
                FeedbackPointer(
                    location="input_bindings.base_revision_ref",
                    rule_id="APPROVAL_BINDING_MISMATCH",
                    hint=(
                        f"ReleaseBundle base_revision_ref '{bundle.change_set.base_revision_ref}' "
                        f"does not match check binding '{ctx.input_bindings.base_revision_ref}'."
                    ),
                )
            )
        if binding_mismatches:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="ReleaseBundle provenance does not match exact CheckInputBinding.",
                pointers=tuple(binding_mismatches),
                reason_codes=("APPROVAL_BINDING_MISMATCH",),
                evidence=base_evidence,
            )

        if bundle.decision.decision is DecisionResult.BLOCK:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="ReleaseBundle governance decision is BLOCK; approval cannot override.",
                reason_codes=("BLOCKED_BY_GOVERNANCE",),
                evidence=base_evidence,
            )

        if bundle.decision.decision is DecisionResult.ALLOW:
            if resolved.approval_record is not None:
                return RawCheckOutcome(
                    outcome=CheckOutcome.BLOCK,
                    failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                    summary="ALLOW ReleaseBundle does not consume an ApprovalRecord.",
                    reason_codes=("UNEXPECTED_APPROVAL_FOR_ALLOW",),
                    evidence=base_evidence,
                )
            auth = authorize_contract_operation(
                bundle.decision,
                bundle.change_set,
                bundle.release_plan,
                bundle.version_resolution,
                GovernanceOperation.PUBLISH,
            )
            if not auth.allowed:
                return RawCheckOutcome(
                    outcome=CheckOutcome.BLOCK,
                    failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                    summary=f"PUBLISH authorization denied: {auth.reason.value}",
                    reason_codes=(auth.reason.value,),
                    evidence=base_evidence,
                )
            return RawCheckOutcome(
                outcome=CheckOutcome.PASS,
                failure_class=CheckFailureClass.NONE,
                summary="PUBLISH authorized by ALLOW governance decision.",
                evidence={**base_evidence, "authorization_reason": auth.reason.value},
            )

        # REVIEW path: enforce exact snapshot scope, bundle digest, and zero conflict
        approval = resolved.approval_record
        if resolved.approval_repository is not None:
            resolver = ReleaseApprovalResolver(resolved.approval_repository)
            if resolver.has_conflict(bundle):
                return RawCheckOutcome(
                    outcome=CheckOutcome.BLOCK,
                    failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                    summary="Persisted approval history contains conflicting review evidence for this ReleaseBundle.",
                    pointers=(
                        FeedbackPointer(
                            location=bundle.release_snapshot.release_snapshot_id,
                            rule_id="APPROVAL_CONFLICT",
                            hint="Conflicting non-approval record exists for the exact release bundle.",
                        ),
                    ),
                    reason_codes=("APPROVAL_CONFLICT",),
                    evidence=base_evidence,
                )
            if approval is None:
                approval = resolver.resolve(bundle)

        if approval is None:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="Missing exact PUBLISH ApprovalRecord for REVIEW ReleaseBundle.",
                pointers=(
                    FeedbackPointer(
                        location=bundle.release_snapshot.release_snapshot_id,
                        rule_id="REVIEW_AUTHORIZATION_REQUIRED",
                        hint="Record exact PUBLISH approval bound to snapshot ID and bundle digest.",
                    ),
                ),
                reason_codes=("REVIEW_AUTHORIZATION_REQUIRED",),
                evidence=base_evidence,
            )

        if approval.scope_reference != bundle.release_snapshot.release_snapshot_id:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="ApprovalRecord scope_reference does not match ReleaseSnapshot ID.",
                pointers=(
                    FeedbackPointer(
                        location=bundle.release_snapshot.release_snapshot_id,
                        rule_id="APPROVAL_SNAPSHOT_MISMATCH",
                        hint="Approval is bound to a different ReleaseSnapshot.",
                    ),
                ),
                reason_codes=("APPROVAL_SNAPSHOT_MISMATCH",),
                evidence={**base_evidence, "approval_id": approval.approval_id},
            )

        if bundle.bundle_digest not in approval.evidence_references:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary="ApprovalRecord does not reference the exact ReleaseBundle digest.",
                pointers=(
                    FeedbackPointer(
                        location=bundle.release_snapshot.release_snapshot_id,
                        rule_id="APPROVAL_DIGEST_MISMATCH",
                        hint="Approval evidence_references must include the exact bundle_digest.",
                    ),
                ),
                reason_codes=("APPROVAL_DIGEST_MISMATCH",),
                evidence={**base_evidence, "approval_id": approval.approval_id},
            )

        review_evidence = project_review_authorization_evidence(approval)
        auth = authorize_contract_operation(
            bundle.decision,
            bundle.change_set,
            bundle.release_plan,
            bundle.version_resolution,
            GovernanceOperation.PUBLISH,
            evidence=review_evidence,
        )
        if not auth.allowed:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.GOVERNANCE_POLICY,
                summary=f"PUBLISH authorization rejected: {auth.reason.value}",
                pointers=(
                    FeedbackPointer(
                        location=bundle.release_snapshot.release_snapshot_id,
                        rule_id=auth.reason.value,
                        hint="Approval record does not authorize PUBLISH for this ReleaseBundle.",
                    ),
                ),
                reason_codes=(auth.reason.value,),
                evidence={**base_evidence, "approval_id": approval.approval_id},
            )

        return RawCheckOutcome(
            outcome=CheckOutcome.PASS,
            failure_class=CheckFailureClass.NONE,
            summary="Exact PUBLISH approval verified for ReleaseBundle.",
            evidence={
                **base_evidence,
                "approval_id": approval.approval_id,
                "authorization_reason": auth.reason.value,
            },
        )

    def _handle_runtime_readiness(ctx: CheckExecutionContext) -> RawCheckOutcome:
        resolved = _resolve_inputs(ctx)
        if (
            resolved.readiness_service is None
            or not resolved.readiness_platform
            or not resolved.readiness_runtime_target
        ):
            return RawCheckOutcome(
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.ENVIRONMENT_PRECONDITION,
                summary="runtime.readiness requires readiness_service, platform, and runtime_target.",
                reason_codes=("READINESS_CONFIGURATION_MISSING",),
            )

        report = resolved.readiness_service.check(
            platform=resolved.readiness_platform,
            runtime_target=resolved.readiness_runtime_target,
        )
        failed_required = [
            chk
            for chk in report.checks
            if chk.required and chk.status.value != "PASS"
        ]
        evidence = {
            "platform": report.platform,
            "runtime_target": report.runtime_target,
            "ready": report.ready,
            "check_count": len(report.checks),
            "failed_required_count": len(failed_required),
        }
        if not report.ready:
            pointers = tuple(
                FeedbackPointer(
                    location=chk.check_id,
                    rule_id=chk.status.value,
                    hint=chk.remediation or chk.summary,
                )
                for chk in failed_required
            )
            return RawCheckOutcome(
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.ENVIRONMENT_PRECONDITION,
                summary=(
                    f"Runtime readiness failed ({len(failed_required)} required probe(s) not ready "
                    f"on {report.platform}:{report.runtime_target})."
                ),
                pointers=pointers,
                reason_codes=tuple(sorted({chk.check_id for chk in failed_required}))
                or ("ENVIRONMENT_NOT_READY",),
                evidence=evidence,
            )

        return RawCheckOutcome(
            outcome=CheckOutcome.PASS,
            failure_class=CheckFailureClass.NONE,
            summary=f"Runtime readiness passed on {report.platform}:{report.runtime_target}.",
            evidence=evidence,
        )

    def _handle_runtime_reconcile(ctx: CheckExecutionContext) -> RawCheckOutcome:
        resolved = _resolve_inputs(ctx)
        if not resolved.candidate_contract_path:
            return RawCheckOutcome(
                outcome=CheckOutcome.INDETERMINATE,
                failure_class=CheckFailureClass.RUNTIME_SCHEMA_DRIFT,
                summary="runtime.reconcile requires candidate_contract_path.",
                reason_codes=("RECONCILE_CONTRACT_PATH_MISSING",),
            )

        service = resolved.reconciliation_service or ReconciliationService()
        try:
            analysis = service.reconcile(
                contract_path=resolved.candidate_contract_path,
                server_name=resolved.reconcile_server_name,
                fallback_platform=resolved.reconcile_fallback_platform,
                fallback_runtime_target=resolved.reconcile_fallback_runtime_target,
                system_column_exclusions=resolved.system_column_exclusions,
            )
        except Exception as exc:
            return RawCheckOutcome(
                outcome=CheckOutcome.INDETERMINATE,
                failure_class=CheckFailureClass.RUNTIME_SCHEMA_DRIFT,
                summary=f"Runtime reconciliation could not observe target: {exc}",
                reason_codes=("RECONCILE_OBSERVATION_FAILED",),
                evidence={"error_type": type(exc).__name__},
            )

        evidence = {
            "platform": analysis.platform,
            "runtime_target": analysis.runtime_target,
            "status": analysis.status.value,
            "observation_fingerprint": analysis.result.observation_fingerprint,
            "difference_count": len(analysis.result.differences),
            "unverified_path_count": len(analysis.result.unverified_paths),
            "excluded_system_column_count": len(analysis.result.excluded_system_columns),
        }

        if analysis.status is RuntimeDriftStatus.IN_SYNC:
            return RawCheckOutcome(
                outcome=CheckOutcome.PASS,
                failure_class=CheckFailureClass.NONE,
                summary=(
                    f"Runtime reconciliation IN_SYNC on {analysis.platform}:{analysis.runtime_target}."
                ),
                evidence=evidence,
            )

        if analysis.status is RuntimeDriftStatus.DRIFT:
            pointers = tuple(
                FeedbackPointer(
                    location=diff.path,
                    rule_id=diff.reason_code.value,
                    hint=f"expected={diff.expected!r} observed={diff.observed!r}",
                )
                for diff in analysis.result.differences
            )
            reason_codes = tuple(
                sorted({diff.reason_code.value for diff in analysis.result.differences})
            )
            return RawCheckOutcome(
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.RUNTIME_SCHEMA_DRIFT,
                summary=(
                    f"Runtime schema drift detected ({len(analysis.result.differences)} difference(s) "
                    f"on {analysis.platform}:{analysis.runtime_target})."
                ),
                pointers=pointers,
                reason_codes=reason_codes or ("RUNTIME_SCHEMA_DRIFT",),
                evidence=evidence,
            )

        unverified_pointers = tuple(
            FeedbackPointer(
                location=path,
                rule_id="UNVERIFIED_RUNTIME_PATH",
                hint="Runtime asset or property could not be observed.",
            )
            for path in analysis.result.unverified_paths
        )
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.RUNTIME_SCHEMA_DRIFT,
            summary=(
                f"Runtime reconciliation INDETERMINATE ({len(analysis.result.unverified_paths)} "
                f"unverified path(s))."
            ),
            pointers=unverified_pointers,
            reason_codes=("RECONCILE_INDETERMINATE",),
            evidence=evidence,
        )

    def _handle_source_recon(ctx: CheckExecutionContext) -> RawCheckOutcome:
        resolved = _resolve_inputs(ctx)
        ct_contract = resolved.control_totals_contract
        if ct_contract is None and resolved.control_totals_contract_path:
            try:
                ct_contract = load_control_totals_contract(
                    resolved.control_totals_contract_path
                )
            except Exception as exc:
                return RawCheckOutcome(
                    outcome=CheckOutcome.BLOCK,
                    failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
                    summary=f"Failed to load control-totals contract: {exc}",
                    pointers=(
                        FeedbackPointer(
                            location=resolved.control_totals_contract_path,
                            rule_id="CONTROL_TOTALS_LOAD_FAILED",
                            hint=str(exc) or "Invalid control-totals contract",
                        ),
                    ),
                    reason_codes=("CONTROL_TOTALS_LOAD_FAILED",),
                )

        ct_snapshot = resolved.control_totals_snapshot
        if ct_snapshot is None and resolved.control_totals_snapshot_path:
            try:
                ct_snapshot = load_control_totals_snapshot(
                    resolved.control_totals_snapshot_path
                )
            except Exception as exc:
                return RawCheckOutcome(
                    outcome=CheckOutcome.BLOCK,
                    failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
                    summary=f"Failed to load control-totals snapshot: {exc}",
                    pointers=(
                        FeedbackPointer(
                            location=resolved.control_totals_snapshot_path,
                            rule_id="CONTROL_TOTALS_SNAPSHOT_LOAD_FAILED",
                            hint=str(exc) or "Invalid control-totals snapshot",
                        ),
                    ),
                    reason_codes=("CONTROL_TOTALS_SNAPSHOT_LOAD_FAILED",),
                )

        return evaluate_control_totals(
            control_totals=ct_contract,
            input_bindings=ctx.input_bindings,
            reader=resolved.control_totals_reader,
            snapshot=ct_snapshot,
            mandatory=resolved.source_recon_mandatory,
        )

    def _handle_dq_datacontract(ctx: CheckExecutionContext) -> RawCheckOutcome:
        resolved = _resolve_inputs(ctx)
        contract = _load_candidate(resolved)
        if contract is None:
            return RawCheckOutcome(
                outcome=CheckOutcome.INDETERMINATE,
                failure_class=CheckFailureClass.ENVIRONMENT_PRECONDITION,
                summary="dq.datacontract requires a candidate ODCS contract.",
                reason_codes=("CANDIDATE_CONTRACT_MISSING",),
            )
        return execute_datacontract_dq_check(
            contract,
            config=resolved.dq_config,
            version_getter=resolved.dq_version_getter,
            datacontract_cls=resolved.dq_datacontract_cls,
        )

    registry = CheckRegistry()
    registry.register(
        CheckSpec(
            check_id="odcs.lint",
            tier=CheckTier.L0_STATIC,
            handler=_handle_odcs_lint,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
            description="Validate ODCS 3.x contract syntax, schema, and quality rule completeness.",
        )
    )
    registry.register(
        CheckSpec(
            check_id="governance.policy",
            tier=CheckTier.L0_STATIC,
            handler=_handle_governance_policy,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
            description="Evaluate lifecycle governance policy with Anti-Reward-Hacking non-weakening guardrails.",
        )
    )
    registry.register(
        CheckSpec(
            check_id="governance.dual_baseline",
            tier=CheckTier.L0_STATIC,
            handler=_handle_governance_dual_baseline,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
            description="Evaluate candidate against both protected main and authoritative prior Prod ContractRelease.",
        )
    )
    registry.register(
        CheckSpec(
            check_id="governance.approval",
            tier=CheckTier.L0_STATIC,
            handler=_handle_governance_approval,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
            description="Verify exact PUBLISH ApprovalRecord binding (snapshot ID, bundle digest, and conflict check).",
        )
    )
    registry.register(
        CheckSpec(
            check_id="runtime.readiness",
            tier=CheckTier.L1_LOCAL_EXEC,
            handler=_handle_runtime_readiness,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
            description="Verify runtime environment and storage prerequisites via ReadinessService probes.",
        )
    )
    registry.register(
        CheckSpec(
            check_id="source.recon",
            tier=CheckTier.L1_LOCAL_EXEC,
            handler=_handle_source_recon,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
            description="Reconcile read-only Public Control-Totals aggregates against pinned snapshot or Bronze reference.",
        )
    )
    registry.register(
        CheckSpec(
            check_id="dq.datacontract",
            tier=CheckTier.L2_CLOUD_RUNTIME,
            handler=_handle_dq_datacontract,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
            description="Execute delegated ODCS quality rules via datacontract-cli>=1.2.0 with declared-vs-executed alignment.",
        )
    )
    registry.register(
        CheckSpec(
            check_id="runtime.reconcile",
            tier=CheckTier.L2_CLOUD_RUNTIME,
            handler=_handle_runtime_reconcile,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
            description="Reconcile governed ODCS contract against live runtime schema with trusted system-column exclusions.",
        )
    )
    return registry
