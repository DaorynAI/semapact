"""TDD tests for Dual-Baseline governance evaluation and stale-baseline freshness recheck."""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest
from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
)
from pydantic import ValidationError as PydanticValidationError

from semapact.application.services.release_workflow import (
    ReleaseFinalizer,
    ReleaseWorkflowService,
)
from semapact.contractops import ContractRelease
from semapact.governance import (
    BaselineKind,
    DecisionResult,
    DualBaselineReasonCode,
    ProdDeploymentEvidence,
    evaluate_dual_baseline,
    select_latest_contract_release,
    verify_dual_baseline_freshness,
)
from semapact.reconciliation import RuntimeDriftStatus


def _contract(
    *,
    contract_id: str = "orders-dp",
    version: str = "1.0.0",
    status: str = "active",
    include_extra_col: bool = False,
    drop_quality: bool = False,
) -> OpenDataContractStandard:
    props = [
        SchemaProperty(
            name="order_id",
            logicalType="string",
            physicalType="varchar(64)",
            required=True,
            primaryKey=True,
        ),
        SchemaProperty(
            name="amount",
            logicalType="number",
            physicalType="decimal(10,2)",
            required=True,
            quality=(
                None
                if drop_quality
                else [
                    DataQuality(
                        id="q-amount-nulls",
                        type="library",
                        metric="nullValues",
                        mustBe=0,
                    )
                ]
            ),
        ),
    ]
    if include_extra_col:
        props.append(
            SchemaProperty(
                name="currency",
                logicalType="string",
                physicalType="varchar(8)",
                required=False,
            )
        )
    return OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id=contract_id,
        name="Orders",
        version=version,
        status=status,
        schema=[SchemaObject(name="orders", properties=props)],
    )


def _finalized_release(
    *,
    base: OpenDataContractStandard,
    candidate: OpenDataContractStandard,
    base_ref: str = "git:prev",
    candidate_ref: str = "git:prod-v1",
) -> ContractRelease:
    if base.model_dump() == candidate.model_dump():
        base = base.model_copy(deep=True)
        base.name = f"{base.name or 'Orders'} (prev)"
    workflow = ReleaseWorkflowService()
    bundle = workflow.assess(
        base,
        candidate,
        base_revision_ref=base_ref,
        candidate_revision_ref=candidate_ref,
    )
    approval = None
    if bundle.decision.decision is DecisionResult.REVIEW:
        approval = workflow.approve(
            bundle,
            actor_reference="github:user:reviewer",
            recorded_at=datetime(2026, 12, 20, 1, 0, tzinfo=UTC),
        )
    return ReleaseFinalizer().finalize(bundle, approval=approval)


def test_dual_baseline_evaluates_main_and_converged_prod_release_with_exact_refs() -> None:
    prod_v1 = _finalized_release(
        base=_contract(version="1.0.0"),
        candidate=_contract(version="1.0.0"),
        base_ref="git:init",
        candidate_ref="git:prod-101",
    )
    # Main already includes the released version 1.0.1
    main_contract = prod_v1.to_contract()
    candidate = _contract(version=prod_v1.contract_version, include_extra_col=True)
    before_cand = copy.deepcopy(candidate)

    evidence = ProdDeploymentEvidence(
        release_id=prod_v1.contract_release_id,
        deployment_status="SUCCEEDED",
        reconciliation_status=RuntimeDriftStatus.IN_SYNC,
        runtime_release_id=prod_v1.contract_release_id,
    )

    assessment = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:feature-abc",
        main_contract=main_contract,
        main_revision_ref="git:main-200",
        prior_prod_release=prod_v1,
        prod_deployment_evidence=evidence,
    )

    assert candidate == before_cand
    assert assessment.is_first_release is False
    assert assessment.decision is DecisionResult.REVIEW
    assert assessment.non_weakening_violation is False
    assert assessment.issues == ()
    assert assessment.main_baseline is not None
    assert assessment.main_baseline.baseline_kind is BaselineKind.PROTECTED_MAIN
    assert assessment.main_baseline.revision_ref == "git:main-200"
    assert assessment.prod_baseline is not None
    assert assessment.prod_baseline.baseline_kind is BaselineKind.PRIOR_PROD_RELEASE
    assert assessment.prod_baseline.release_id == prod_v1.contract_release_id
    assert assessment.prod_baseline.revision_ref == "git:prod-101"
    assert assessment.prod_baseline.contract_version == prod_v1.contract_version

    # Frozen immutability
    with pytest.raises(PydanticValidationError):
        assessment.decision = DecisionResult.ALLOW  # type: ignore[misc]

    # Deterministic ID across identical calls
    assessment_2 = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:feature-abc",
        main_contract=main_contract,
        main_revision_ref="git:main-200",
        prior_prod_release=prod_v1,
        prod_deployment_evidence=evidence,
    )
    assert assessment_2.assessment_id == assessment.assessment_id


def test_dual_baseline_detects_non_weakening_against_either_baseline() -> None:
    prod_v1 = _finalized_release(
        base=_contract(version="1.0.0"),
        candidate=_contract(version="1.0.0"),
        candidate_ref="git:prod-101",
    )
    # Even if main somehow had no quality rule, prod_v1 DOES have the quality rule!
    main_without_dq = _contract(version=prod_v1.contract_version, drop_quality=True)
    candidate_without_dq = _contract(version=prod_v1.contract_version, drop_quality=True)

    assessment = evaluate_dual_baseline(
        candidate_contract=candidate_without_dq,
        candidate_revision_ref="git:feat-sneaky",
        main_contract=main_without_dq,
        main_revision_ref="git:main-201",
        prior_prod_release=prod_v1,
        prod_deployment_evidence=ProdDeploymentEvidence(
            release_id=prod_v1.contract_release_id,
            deployment_status="SUCCEEDED",
            reconciliation_status=RuntimeDriftStatus.IN_SYNC,
            runtime_release_id=prod_v1.contract_release_id,
        ),
    )

    assert assessment.non_weakening_violation is True
    assert assessment.prod_baseline is not None
    assert assessment.prod_baseline.decision.policy.non_weakening_violation is True


def test_dual_baseline_first_release_distinguishes_legitimate_from_missing_baseline() -> None:
    main_contract = _contract(version="1.0.0", status="draft")
    candidate = _contract(version="1.0.0", status="active")

    # 1. Legitimate initial release requires explicit initial_release=True AND verified empty history
    valid_first = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand-init",
        main_contract=main_contract,
        main_revision_ref="git:main-init",
        prior_prod_release=None,
        initial_release=True,
        prod_history_verified_empty=True,
    )
    assert valid_first.is_first_release is True
    assert valid_first.issues == ()
    assert valid_first.prod_baseline is None
    assert valid_first.decision is DecisionResult.ALLOW

    # 2. Missing prior prod release without initial_release=True MUST fail closed
    missing_prod = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand-init",
        main_contract=main_contract,
        main_revision_ref="git:main-init",
        prior_prod_release=None,
    )
    assert missing_prod.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.PROD_BASELINE_MISSING
        for issue in missing_prod.issues
    )

    # 3. initial_release=True without verified empty history MUST fail closed
    unconfirmed = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand-init",
        main_contract=main_contract,
        main_revision_ref="git:main-init",
        prior_prod_release=None,
        initial_release=True,
        prod_history_verified_empty=False,
    )
    assert unconfirmed.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.FIRST_RELEASE_UNCONFIRMED
        for issue in unconfirmed.issues
    )

    # 4. Lookup error MUST fail closed even if initial_release=True
    lookup_err = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand-init",
        main_contract=main_contract,
        main_revision_ref="git:main-init",
        prior_prod_release=None,
        initial_release=True,
        prod_history_verified_empty=True,
        prod_baseline_error="Git history read timeout",
    )
    assert lookup_err.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.PROD_BASELINE_LOOKUP_FAILED
        for issue in lookup_err.issues
    )

    # 5. initial_release=True when a prior Prod release actually exists MUST fail closed
    prod_v1 = _finalized_release(
        base=_contract(version="1.0.0"),
        candidate=_contract(version="1.0.0"),
        candidate_ref="git:prod-101",
    )
    conflict_initial = evaluate_dual_baseline(
        candidate_contract=_contract(version=prod_v1.contract_version),
        candidate_revision_ref="git:cand-2",
        main_contract=prod_v1.to_contract(),
        main_revision_ref="git:main-2",
        prior_prod_release=prod_v1,
        initial_release=True,
        prod_deployment_evidence=ProdDeploymentEvidence(
            release_id=prod_v1.contract_release_id,
            deployment_status="SUCCEEDED",
            reconciliation_status=RuntimeDriftStatus.IN_SYNC,
        ),
    )
    assert conflict_initial.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.INITIAL_RELEASE_CONFLICT
        for issue in conflict_initial.issues
    )


def test_dual_baseline_blocks_publication_vs_prod_deployment_divergence() -> None:
    prod_v1 = _finalized_release(
        base=_contract(version="1.0.0"),
        candidate=_contract(version="1.0.0"),
        candidate_ref="git:prod-101",
    )
    main_contract = prod_v1.to_contract()
    candidate = _contract(version=prod_v1.contract_version)

    # Case A: Missing Prod deployment evidence
    missing_ev = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand",
        main_contract=main_contract,
        main_revision_ref="git:main",
        prior_prod_release=prod_v1,
        prod_deployment_evidence=None,
    )
    assert missing_ev.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.PROD_DEPLOYMENT_EVIDENCE_MISSING
        for issue in missing_ev.issues
    )

    # Case B: Published release's Prod deployment FAILED
    failed_deploy = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand",
        main_contract=main_contract,
        main_revision_ref="git:main",
        prior_prod_release=prod_v1,
        prod_deployment_evidence=ProdDeploymentEvidence(
            release_id=prod_v1.contract_release_id,
            deployment_status="FAILED",
            reconciliation_status=None,
        ),
    )
    assert failed_deploy.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.PROD_DEPLOYMENT_FAILED
        for issue in failed_deploy.issues
    )

    # Case C: Deployment succeeded but reconciliation is DRIFT or INDETERMINATE (not IN_SYNC)
    for bad_recon in (RuntimeDriftStatus.DRIFT, RuntimeDriftStatus.INDETERMINATE, None):
        not_converged = evaluate_dual_baseline(
            candidate_contract=candidate,
            candidate_revision_ref="git:cand",
            main_contract=main_contract,
            main_revision_ref="git:main",
            prior_prod_release=prod_v1,
            prod_deployment_evidence=ProdDeploymentEvidence(
                release_id=prod_v1.contract_release_id,
                deployment_status="SUCCEEDED",
                reconciliation_status=bad_recon,
            ),
        )
        assert not_converged.decision is DecisionResult.BLOCK
        assert any(
            issue.code is DualBaselineReasonCode.PROD_DEPLOYMENT_NOT_CONVERGED
            for issue in not_converged.issues
        )

    # Case D: Deployment evidence references a different release than ledger latest
    divergent_release = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand",
        main_contract=main_contract,
        main_revision_ref="git:main",
        prior_prod_release=prod_v1,
        prod_deployment_evidence=ProdDeploymentEvidence(
            release_id="other-older-release-id",
            deployment_status="SUCCEEDED",
            reconciliation_status=RuntimeDriftStatus.IN_SYNC,
        ),
    )
    assert divergent_release.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.PROD_PUBLICATION_DEPLOYMENT_DIVERGENCE
        for issue in divergent_release.issues
    )

    # Case E: Runtime observed Prod release conflicts with ledger latest release
    runtime_conflict = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand",
        main_contract=main_contract,
        main_revision_ref="git:main",
        prior_prod_release=prod_v1,
        prod_deployment_evidence=ProdDeploymentEvidence(
            release_id=prod_v1.contract_release_id,
            deployment_status="SUCCEEDED",
            reconciliation_status=RuntimeDriftStatus.IN_SYNC,
            runtime_release_id="stale-runtime-release-id",
        ),
    )
    assert runtime_conflict.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.PROD_RUNTIME_LEDGER_CONFLICT
        for issue in runtime_conflict.issues
    )


def test_stale_baseline_recheck_rejects_superseded_main_or_prod_baselines() -> None:
    prod_v1 = _finalized_release(
        base=_contract(version="1.0.0"),
        candidate=_contract(version="1.0.0"),
        candidate_ref="git:prod-101",
    )
    assessment = evaluate_dual_baseline(
        candidate_contract=_contract(version=prod_v1.contract_version),
        candidate_revision_ref="git:cand-1",
        main_contract=prod_v1.to_contract(),
        main_revision_ref="git:main-100",
        prior_prod_release=prod_v1,
        prod_deployment_evidence=ProdDeploymentEvidence(
            release_id=prod_v1.contract_release_id,
            deployment_status="SUCCEEDED",
            reconciliation_status=RuntimeDriftStatus.IN_SYNC,
        ),
    )

    fresh = verify_dual_baseline_freshness(
        assessment,
        current_main_revision_ref="git:main-100",
        current_prod_release_id=prod_v1.contract_release_id,
        current_prod_revision_ref="git:prod-101",
    )
    assert fresh.fresh is True
    assert fresh.issues == ()

    stale_main = verify_dual_baseline_freshness(
        assessment,
        current_main_revision_ref="git:main-101-moved",
        current_prod_release_id=prod_v1.contract_release_id,
    )
    assert stale_main.fresh is False
    assert any(
        issue.code is DualBaselineReasonCode.STALE_MAIN_BASELINE
        for issue in stale_main.issues
    )

    stale_prod = verify_dual_baseline_freshness(
        assessment,
        current_main_revision_ref="git:main-100",
        current_prod_release_id="newer-prod-release-999",
    )
    assert stale_prod.fresh is False
    assert any(
        issue.code is DualBaselineReasonCode.STALE_PROD_BASELINE
        for issue in stale_prod.issues
    )

    # First-release freshness fails if a concurrent Prod release appeared before publish
    first_assessment = evaluate_dual_baseline(
        candidate_contract=_contract(version="1.0.0", status="active"),
        candidate_revision_ref="git:cand-init",
        main_contract=_contract(version="1.0.0", status="draft"),
        main_revision_ref="git:main-init",
        prior_prod_release=None,
        initial_release=True,
        prod_history_verified_empty=True,
    )
    first_stale = verify_dual_baseline_freshness(
        first_assessment,
        current_main_revision_ref="git:main-init",
        current_prod_release_id=prod_v1.contract_release_id,
    )
    assert first_stale.fresh is False
    assert any(
        issue.code is DualBaselineReasonCode.STALE_PROD_BASELINE
        for issue in first_stale.issues
    )

    # First-release freshness also fails if current_prod_revision_ref is non-empty even when ID is None
    first_stale_rev = verify_dual_baseline_freshness(
        first_assessment,
        current_main_revision_ref="git:main-init",
        current_prod_release_id=None,
        current_prod_revision_ref="git:prod-appeared",
    )
    assert first_stale_rev.fresh is False
    assert any(
        issue.code is DualBaselineReasonCode.STALE_PROD_BASELINE
        for issue in first_stale_rev.issues
    )


def test_select_latest_contract_release_uses_semver_not_uuid_order_and_fails_closed() -> None:
    rel_1 = _finalized_release(
        base=_contract(version="1.0.0"),
        candidate=_contract(version="1.0.0"),
        base_ref="git:v1-base",
        candidate_ref="git:v1",
    )
    rel_2 = _finalized_release(
        base=_contract(version="1.9.0"),
        candidate=_contract(version="1.9.0", include_extra_col=True),
        base_ref="git:v1-9",
        candidate_ref="git:v1-10",
    )
    rel_3 = _finalized_release(
        base=_contract(version="2.0.0"),
        candidate=_contract(version="2.0.0"),
        base_ref="git:v2-base",
        candidate_ref="git:v2",
    )
    # Deliberately pass unsorted / reversed / UUID-ordered sequences
    assert select_latest_contract_release(()) is None
    assert select_latest_contract_release((rel_3, rel_1, rel_2)) == rel_3
    assert select_latest_contract_release((rel_1, rel_3, rel_2)) == rel_3
    assert select_latest_contract_release((rel_2, rel_1)) == rel_2

    # Unparseable semver fails closed
    bad_ver = rel_1.model_copy(update={"contract_version": "not-semver"})
    with pytest.raises(ValueError, match="semantic version"):
        select_latest_contract_release((rel_1, bad_ver))

    # Ambiguous duplicate max semver with different release IDs fails closed
    dup_max = rel_3.model_copy(update={"contract_release_id": "different-release-id"})
    with pytest.raises(ValueError, match="Ambiguous"):
        select_latest_contract_release((rel_3, dup_max))


def test_dual_baseline_flags_empty_main_contract_id_as_mismatch() -> None:
    candidate = _contract(version="1.0.0", status="active")
    main_empty_id = _contract(contract_id="", version="1.0.0", status="active")

    assessment = evaluate_dual_baseline(
        candidate_contract=candidate,
        candidate_revision_ref="git:cand",
        main_contract=main_empty_id,
        main_revision_ref="git:main",
        prior_prod_release=None,
        initial_release=True,
        prod_history_verified_empty=True,
    )
    assert assessment.decision is DecisionResult.BLOCK
    assert any(
        issue.code is DualBaselineReasonCode.BASELINE_CONTRACT_ID_MISMATCH
        and issue.baseline is BaselineKind.PROTECTED_MAIN
        for issue in assessment.issues
    )
