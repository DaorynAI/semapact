"""Application workflow for target-neutral formal contract releases."""

from __future__ import annotations

from datetime import datetime

from open_data_contract_standard.model import OpenDataContractStandard

from semapact.application.models.release import (
    ReleaseBundle,
    build_contract_release,
    build_release_bundle,
)
from semapact.application.services.release_planning import ReleasePlanningService
from semapact.approval import ApprovalRecord, build_approval_record
from semapact.approval.evidence import project_review_authorization_evidence
from semapact.contractops import (
    ContractRelease,
    ReviewEvidenceAction,
    authorize_contract_operation,
    build_release_snapshot,
)
from semapact.exceptions import (
    ContractOpsAuthorizationError,
    ReleaseValidationError,
    ValidationError,
)
from semapact.governance import DecisionResult, GovernanceOperation
from semapact.lifecycle.status import (
    LifecycleStatus,
    normalize_status,
    prepare_contract_for_formal_release,
)


class ReleaseWorkflowService:
    """Assess and approve target-neutral formal contract releases."""

    def __init__(
        self,
        *,
        planning_service: ReleasePlanningService | None = None,
    ) -> None:
        self._planning = planning_service or ReleasePlanningService()

    def assess(
        self,
        base_contract: OpenDataContractStandard,
        candidate_contract: OpenDataContractStandard,
        *,
        base_revision_ref: str,
        candidate_revision_ref: str,
        authority_reference: str | None = None,
        activate_for_initial_release: bool = False,
    ) -> ReleaseBundle:
        """Build one immutable target-neutral formal release bundle."""
        effective_candidate = prepare_contract_for_formal_release(
            candidate_contract,
            activate_for_initial_release=activate_for_initial_release,
        )
        planning = self._planning.plan(
            base_contract,
            effective_candidate,
            base_revision_ref=base_revision_ref,
            candidate_revision_ref=candidate_revision_ref,
            authority_reference=authority_reference,
        )
        snapshot = build_release_snapshot(
            effective_candidate,
            candidate_revision_ref=candidate_revision_ref,
            decision=planning.decision,
            change_set=planning.change_set,
            release_plan=planning.release_plan,
            version_resolution=planning.version_resolution,
        )
        return build_release_bundle(
            decision=planning.decision,
            change_set=planning.change_set,
            release_plan=planning.release_plan,
            version_resolution=planning.version_resolution,
            release_snapshot=snapshot,
        )

    def approve(
        self,
        bundle: ReleaseBundle,
        *,
        actor_reference: str,
        recorded_at: datetime,
        comment: str | None = None,
    ) -> ApprovalRecord:
        """Create explicit approval evidence for custom/manual REVIEW workflows."""
        if bundle.decision.decision is not DecisionResult.REVIEW:
            raise ValidationError(
                "Explicit release approval is only required for REVIEW releases"
            )
        return build_approval_record(
            decision_id=bundle.decision.decision_id,
            change_set_id=bundle.change_set.change_set_id,
            release_plan_id=bundle.release_plan.release_plan_id,
            version_resolution_id=bundle.version_resolution.version_resolution_id,
            operation=GovernanceOperation.PUBLISH,
            action=ReviewEvidenceAction.APPROVE,
            actor_reference=actor_reference,
            recorded_at=recorded_at,
            scope_reference=bundle.release_snapshot.release_snapshot_id,
            comment=comment,
            evidence_references=(bundle.bundle_digest,),
        )


class ReleaseFinalizer:
    """Authorize one exact ReleaseBundle and construct its ContractRelease fact."""

    def finalize(
        self,
        bundle: ReleaseBundle,
        *,
        approval: ApprovalRecord | None = None,
    ) -> ContractRelease:
        """Finalize domain state without persisting or materializing projections."""
        snapshot_contract = bundle.release_snapshot.to_contract()
        try:
            snapshot_status = normalize_status(snapshot_contract.status)
        except ValueError as exc:
            raise ReleaseValidationError(
                f"Cannot finalize ReleaseBundle with invalid contract status: {exc}"
            ) from exc
        if snapshot_status is LifecycleStatus.DRAFT:
            raise ReleaseValidationError(
                "Cannot finalize a ReleaseBundle whose snapshot status is still 'draft'; "
                "explicit draft -> active activation must occur before ReleaseBundle creation."
            )

        evidence = None
        if bundle.decision.decision is DecisionResult.REVIEW:
            if approval is None:
                raise ContractOpsAuthorizationError(
                    "Formal release requires approval for REVIEW"
                )
            if approval.scope_reference != bundle.release_snapshot.release_snapshot_id:
                raise ValidationError(
                    "ApprovalRecord is not scoped to the exact ReleaseSnapshot"
                )
            if bundle.bundle_digest not in approval.evidence_references:
                raise ValidationError(
                    "ApprovalRecord does not reference the exact ReleaseBundle digest"
                )
            evidence = project_review_authorization_evidence(approval)
        elif approval is not None:
            raise ValidationError("ALLOW release does not consume an ApprovalRecord")

        authorization = authorize_contract_operation(
            bundle.decision,
            bundle.change_set,
            bundle.release_plan,
            bundle.version_resolution,
            GovernanceOperation.PUBLISH,
            evidence=evidence,
        )
        if not authorization.allowed:
            raise ContractOpsAuthorizationError(
                "Formal release is not authorized: "
                f"{authorization.reason.value}"
            )
        return build_contract_release(bundle)
