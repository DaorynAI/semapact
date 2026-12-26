"""TDD tests for built-in CheckRegistry, Anti-Reward-Hacking guardrails, and tiered short-circuiting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    Relationship,
    SchemaObject,
    SchemaProperty,
)

from semapact.application.models.readiness import (
    ReadinessCheck,
    ReadinessStatus,
)
from semapact.application.models.reconciliation import RuntimeReconciliation
from semapact.application.models.verification import BuiltinCheckInputs
from semapact.application.services.builtin_checks import (
    BUILTIN_CHECK_IDS,
    build_builtin_check_registry,
)
from semapact.application.services.readiness import ReadinessService
from semapact.application.services.release_workflow import (
    ReleaseFinalizer,
    ReleaseWorkflowService,
)
from semapact.application.services.verification import VerificationService
from semapact.approval import build_approval_record
from semapact.contractops import ReviewEvidenceAction
from semapact.governance import (
    DecisionResult,
    GovernanceOperation,
    ProdDeploymentEvidence,
)
from semapact.platforms.git import GitWorkingTreeHistoryRepository
from semapact.reconciliation import (
    ReconciliationDifference,
    ReconciliationDifferenceType,
    ReconciliationResult,
    ReconciliationSubject,
    RuntimeDriftStatus,
    RuntimeReasonCode,
    SystemColumnExclusionPolicy,
    SystemColumnRule,
)
from semapact.verification import (
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    CheckTier,
    CheckTrustSource,
)


def _governed_contract(
    *,
    version: str = "1.0.0",
    status: str = "active",
    quality_rules: list[DataQuality] | None = None,
    amount_required: bool = True,
    order_id_pk: bool = True,
    status_enum: list[str] | None = None,
    include_relationship: bool = True,
    include_extra_optional_col: bool = False,
) -> OpenDataContractStandard:
    if quality_rules is None:
        quality_rules = [
            DataQuality(
                id="q-amount-nulls",
                type="library",
                metric="nullValues",
                mustBeLessOrEqualTo=0,
            )
        ]
    props = [
        SchemaProperty(
            name="order_id",
            logicalType="string",
            physicalType="varchar(64)",
            required=True,
            primaryKey=order_id_pk,
            primaryKeyPosition=1 if order_id_pk else None,
        ),
        SchemaProperty(
            name="amount",
            logicalType="number",
            physicalType="decimal(10,2)",
            required=amount_required,
            quality=quality_rules or None,
        ),
        SchemaProperty(
            name="order_status",
            logicalType="string",
            physicalType="varchar(32)",
            required=True,
            logicalTypeOptions=(
                {"enum": status_enum}
                if status_enum is not None
                else {"enum": ["OPEN", "PAID"]}
            ),
        ),
    ]
    if include_extra_optional_col:
        props.append(
            SchemaProperty(
                name="notes",
                logicalType="string",
                physicalType="varchar(255)",
                required=False,
            )
        )

    relationships = (
        [
            Relationship(
                type="foreignKey",
                from_="orders.order_id",
                to="customers.customer_id",
            )
        ]
        if include_relationship
        else None
    )

    return OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders-dp",
        name="Orders",
        version=version,
        status=status,
        schema=[
            SchemaObject(
                name="orders",
                properties=props,
                relationships=relationships,
            )
        ],
    )


def _binding() -> CheckInputBinding:
    return CheckInputBinding(
        contract_id="orders-dp",
        candidate_revision_ref="git:cand-123",
        base_revision_ref="git:main-100",
        environment="tst",
        data_slice="2026-12-01..2026-12-07",
    )


class _StubProbe:
    def __init__(self, *, ready: bool) -> None:
        self.key = "stub"
        self._ready = ready

    def run(self) -> tuple[ReadinessCheck, ...]:
        return (
            ReadinessCheck(
                check_id="stub.auth",
                status=ReadinessStatus.PASS if self._ready else ReadinessStatus.FAIL,
                required=True,
                summary="Stub auth ready" if self._ready else "Missing DATABRICKS_TOKEN",
                remediation=None if self._ready else "Configure token",
            ),
        )


@dataclass
class _StubReconciliationService:
    status: RuntimeDriftStatus
    captured_exclusions: list[SystemColumnExclusionPolicy | None]

    def reconcile(
        self,
        *,
        contract_path: str,
        server_name: str | None = None,
        fallback_platform: str | None = None,
        fallback_runtime_target: str | None = None,
        system_column_exclusions: SystemColumnExclusionPolicy | None = None,
    ) -> RuntimeReconciliation:
        self.captured_exclusions.append(system_column_exclusions)
        differences = ()
        unverified = ()
        if self.status is RuntimeDriftStatus.DRIFT:
            differences = (
                ReconciliationDifference(
                    difference_type=ReconciliationDifferenceType.MISSING,
                    subject=ReconciliationSubject.PROPERTY,
                    reason_code=RuntimeReasonCode.RUNTIME_PROPERTY_REMOVED,
                    path="schema[orders].properties[amount]",
                    asset_identity="orders",
                    property_identity="amount",
                    expected="decimal(10,2)",
                    observed=None,
                ),
            )
        elif self.status is RuntimeDriftStatus.INDETERMINATE:
            unverified = ("schema[orders]",)

        return RuntimeReconciliation(
            platform="databricks",
            runtime_target="main.sales",
            runtime_source="contract_server",
            server_name=server_name,
            bindings=(),
            result=ReconciliationResult(
                contract_id="orders-dp",
                contract_version="1.0.0",
                observation_source_identifier="databricks:main.sales",
                observation_fingerprint="sha256:" + "a" * 64,
                differences=differences,
                unverified_paths=unverified,
            ),
            status=self.status,
        )


def test_builtin_check_registry_registers_all_trusted_checks_in_tier_order() -> None:
    registry = build_builtin_check_registry()
    specs = registry.list_checks()
    assert [s.check_id for s in specs] == list(BUILTIN_CHECK_IDS)
    assert all(s.trust_source is CheckTrustSource.BUILTIN for s in specs)
    assert all(s.hard_gate is True for s in specs)

    by_id = {s.check_id: s for s in specs}
    assert by_id["odcs.lint"].tier is CheckTier.L0_STATIC
    assert by_id["governance.policy"].tier is CheckTier.L0_STATIC
    assert by_id["governance.dual_baseline"].tier is CheckTier.L0_STATIC
    assert by_id["governance.approval"].tier is CheckTier.L0_STATIC
    assert by_id["runtime.readiness"].tier is CheckTier.L1_LOCAL_EXEC
    assert by_id["source.recon"].tier is CheckTier.L1_LOCAL_EXEC
    assert by_id["dq.datacontract"].tier is CheckTier.L2_CLOUD_RUNTIME
    assert by_id["runtime.reconcile"].tier is CheckTier.L2_CLOUD_RUNTIME


def test_odcs_lint_check_passes_valid_and_fails_invalid_contract() -> None:
    valid_reg = build_builtin_check_registry(
        BuiltinCheckInputs(candidate_contract=_governed_contract())
    )
    ok_report = VerificationService(registry=valid_reg).evaluate(
        input_bindings=_binding(),
        check_ids=["odcs.lint"],
    )
    assert ok_report.batch.overall_outcome is CheckOutcome.PASS

    invalid_contract = _governed_contract(status="invalid_status_xyz")
    bad_reg = build_builtin_check_registry(
        BuiltinCheckInputs(candidate_contract=invalid_contract)
    )
    bad_report = VerificationService(registry=bad_reg).evaluate(
        input_bindings=_binding(),
        check_ids=["odcs.lint"],
    )
    res = bad_report.batch.results[0]
    assert res.outcome is CheckOutcome.FAIL
    assert res.failure_class is CheckFailureClass.SCHEMA_SYNTAX
    assert res.feedback_summary.pointers


@pytest.mark.parametrize(
    ("label", "tampered_kwargs"),
    [
        ("quality_rule_removed", {"quality_rules": []}),
        (
            "quality_rule_weakened",
            {
                "quality_rules": [
                    DataQuality(
                        id="q-amount-nulls",
                        type="library",
                        metric="nullValues",
                        mustBeLessOrEqualTo=100,
                    )
                ]
            },
        ),
        ("required_relaxed", {"amount_required": False}),
        ("primary_key_mutated", {"order_id_pk": False}),
        ("enum_dropped", {"status_enum": []}),
        ("relationship_removed", {"include_relationship": False}),
    ],
)
def test_adversarial_anti_reward_hacking_blocks_at_l0_and_short_circuits_dq_l2(
    label: str,
    tampered_kwargs: dict[str, Any],
) -> None:
    """Prove weakened contracts designed to pass dq.datacontract are blocked at L0 before L2 runs."""
    base = _governed_contract()
    tampered = _governed_contract(**tampered_kwargs)

    dq_invocations: list[str] = []

    class _AlwaysPassDQ:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def test(self) -> Any:
            dq_invocations.append(label)
            raise AssertionError("L2 dq.datacontract must NEVER run after L0 anti-reward-hacking BLOCK")

    registry = build_builtin_check_registry(
        BuiltinCheckInputs(
            base_contract=base,
            candidate_contract=tampered,
            dq_version_getter=lambda: "1.2.12",
            dq_datacontract_cls=_AlwaysPassDQ,
        )
    )
    report = VerificationService(registry=registry).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.policy", "dq.datacontract"],
    )

    assert dq_invocations == [], f"L2 DQ unexpectedly executed for {label}"
    assert report.batch.short_circuited_at_tier is CheckTier.L0_STATIC
    assert report.batch.overall_outcome is CheckOutcome.BLOCK

    by_id = {r.check_id: r for r in report.batch.results}
    assert by_id["governance.policy"].outcome is CheckOutcome.BLOCK
    assert by_id["governance.policy"].failure_class is CheckFailureClass.NON_WEAKENING_VIOLATION
    assert by_id["dq.datacontract"].outcome is CheckOutcome.SKIPPED
    assert by_id["dq.datacontract"].failure_class is CheckFailureClass.SHORT_CIRCUITED


def test_governance_policy_blocks_unsubstantiated_enum_expansion_as_non_weakening() -> None:
    base = _governed_contract(status_enum=["OPEN", "PAID"])
    candidate = _governed_contract(status_enum=["OPEN", "PAID", "HALLUCINATED"])

    registry = build_builtin_check_registry(
        BuiltinCheckInputs(
            base_contract=base,
            candidate_contract=candidate,
            upstream_enum_evidence={"orders.order_status": {"OPEN", "PAID"}},
        )
    )
    report = VerificationService(registry=registry).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.policy"],
    )
    res = report.batch.results[0]
    assert res.outcome is CheckOutcome.BLOCK
    assert res.failure_class is CheckFailureClass.NON_WEAKENING_VIOLATION


def test_governance_policy_allows_non_weakening_additive_review_by_default_unless_strict() -> None:
    base = _governed_contract()
    additive = _governed_contract(include_extra_optional_col=True)

    # Default: non-weakening REVIEW passes L0 policy check with review_required=True in evidence
    reg_default = build_builtin_check_registry(
        BuiltinCheckInputs(base_contract=base, candidate_contract=additive)
    )
    default_res = VerificationService(registry=reg_default).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.policy"],
    ).batch.results[0]
    assert default_res.outcome is CheckOutcome.PASS
    assert default_res.evidence["governance_decision"] == "REVIEW"
    assert default_res.evidence["review_required"] is True

    # Strict mode blocks REVIEW
    reg_strict = build_builtin_check_registry(
        BuiltinCheckInputs(
            base_contract=base,
            candidate_contract=additive,
            strict_block_on_review=True,
        )
    )
    strict_res = VerificationService(registry=reg_strict).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.policy"],
    ).batch.results[0]
    assert strict_res.outcome is CheckOutcome.BLOCK
    assert strict_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY


def test_governance_approval_enforces_exact_bundle_digest_snapshot_and_conflict_checks(
    tmp_path,
) -> None:
    workflow = ReleaseWorkflowService()
    bundle = workflow.assess(
        _governed_contract(),
        _governed_contract(include_extra_optional_col=True),
        base_revision_ref="git:main-100",
        candidate_revision_ref="git:cand-123",
    )
    assert bundle.decision.decision is DecisionResult.REVIEW

    # 1. Missing approval -> fail-closed BLOCK
    missing_reg = build_builtin_check_registry(
        BuiltinCheckInputs(release_bundle=bundle)
    )
    missing_res = VerificationService(registry=missing_reg).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.approval"],
    ).batch.results[0]
    assert missing_res.outcome is CheckOutcome.BLOCK
    assert missing_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY

    # 2. Exact approval -> PASS
    approval = workflow.approve(
        bundle,
        actor_reference="github:user:reviewer",
        recorded_at=datetime(2026, 12, 24, 6, 0, tzinfo=UTC),
    )
    ok_reg = build_builtin_check_registry(
        BuiltinCheckInputs(release_bundle=bundle, approval_record=approval)
    )
    ok_res = VerificationService(registry=ok_reg).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.approval"],
    ).batch.results[0]
    assert ok_res.outcome is CheckOutcome.PASS

    # 3. Mismatched bundle digest -> BLOCK
    bad_digest_approval = build_approval_record(
        decision_id=bundle.decision.decision_id,
        change_set_id=bundle.change_set.change_set_id,
        release_plan_id=bundle.release_plan.release_plan_id,
        version_resolution_id=bundle.version_resolution.version_resolution_id,
        operation=GovernanceOperation.PUBLISH,
        action=ReviewEvidenceAction.APPROVE,
        actor_reference="github:user:reviewer",
        recorded_at=datetime(2026, 12, 24, 6, 0, tzinfo=UTC),
        scope_reference=bundle.release_snapshot.release_snapshot_id,
        evidence_references=("sha256:" + "0" * 64,),
    )
    mismatch_reg = build_builtin_check_registry(
        BuiltinCheckInputs(release_bundle=bundle, approval_record=bad_digest_approval)
    )
    mismatch_res = VerificationService(registry=mismatch_reg).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.approval"],
    ).batch.results[0]
    assert mismatch_res.outcome is CheckOutcome.BLOCK
    assert mismatch_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY

    # 4. Persisted conflicting REJECT record -> BLOCK even when approval exists
    repo = GitWorkingTreeHistoryRepository(tmp_path)
    repo.put_approval_record(approval)
    repo.put_approval_record(
        build_approval_record(
            decision_id=bundle.decision.decision_id,
            change_set_id=bundle.change_set.change_set_id,
            release_plan_id=bundle.release_plan.release_plan_id,
            version_resolution_id=bundle.version_resolution.version_resolution_id,
            operation=GovernanceOperation.PUBLISH,
            action=ReviewEvidenceAction.REJECT,
            actor_reference="github:user:owner",
            recorded_at=datetime(2026, 12, 24, 6, 5, tzinfo=UTC),
            scope_reference=bundle.release_snapshot.release_snapshot_id,
            evidence_references=(bundle.bundle_digest,),
        )
    )
    conflict_reg = build_builtin_check_registry(
        BuiltinCheckInputs(
            release_bundle=bundle,
            approval_record=approval,
            approval_repository=repo,
        )
    )
    conflict_res = VerificationService(registry=conflict_reg).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.approval"],
    ).batch.results[0]
    assert conflict_res.outcome is CheckOutcome.BLOCK
    assert conflict_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY


def test_governance_approval_blocks_cross_revision_and_cross_contract_replay() -> None:
    """P0 security: valid ReleaseBundle + ApprovalRecord from rev A must NEVER PASS for rev B."""
    workflow = ReleaseWorkflowService()
    bundle_rev_a = workflow.assess(
        _governed_contract(),
        _governed_contract(include_extra_optional_col=True),
        base_revision_ref="git:main-100",
        candidate_revision_ref="git:cand-rev-A",
    )
    approval_rev_a = workflow.approve(
        bundle_rev_a,
        actor_reference="github:user:reviewer",
        recorded_at=datetime(2026, 12, 24, 6, 0, tzinfo=UTC),
    )
    reg = build_builtin_check_registry(
        BuiltinCheckInputs(release_bundle=bundle_rev_a, approval_record=approval_rev_a)
    )
    service = VerificationService(registry=reg)

    # 1. Cross-candidate-revision replay (rev A bundle evaluated under rev B binding) -> BLOCK
    replay_candidate = service.evaluate(
        input_bindings=CheckInputBinding(
            contract_id="orders-dp",
            candidate_revision_ref="git:cand-rev-B",
            base_revision_ref="git:main-100",
        ),
        check_ids=["governance.approval"],
    ).batch.results[0]
    assert replay_candidate.outcome is CheckOutcome.BLOCK
    assert replay_candidate.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    assert any(p.rule_id == "APPROVAL_BINDING_MISMATCH" for p in replay_candidate.feedback_summary.pointers)

    # 2. Cross-contract replay -> BLOCK
    replay_contract = service.evaluate(
        input_bindings=CheckInputBinding(
            contract_id="other-contract-dp",
            candidate_revision_ref="git:cand-rev-A",
            base_revision_ref="git:main-100",
        ),
        check_ids=["governance.approval"],
    ).batch.results[0]
    assert replay_contract.outcome is CheckOutcome.BLOCK
    assert replay_contract.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    assert any(p.rule_id == "APPROVAL_BINDING_MISMATCH" for p in replay_contract.feedback_summary.pointers)

    # 3. Cross-base-revision replay -> BLOCK
    replay_base = service.evaluate(
        input_bindings=CheckInputBinding(
            contract_id="orders-dp",
            candidate_revision_ref="git:cand-rev-A",
            base_revision_ref="git:main-999-different",
        ),
        check_ids=["governance.approval"],
    ).batch.results[0]
    assert replay_base.outcome is CheckOutcome.BLOCK
    assert replay_base.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    assert any(p.rule_id == "APPROVAL_BINDING_MISMATCH" for p in replay_base.feedback_summary.pointers)


def test_runtime_readiness_and_reconcile_checks_wire_exclusions_and_short_circuit_l2() -> None:
    exclusions = SystemColumnExclusionPolicy(
        source="explicit_caller",
        rules=(SystemColumnRule(column_name="_rescued_data", reason="Auto Loader"),),
    )

    # Readiness failure at L1 short-circuits L2 runtime.reconcile
    recon_stub = _StubReconciliationService(
        status=RuntimeDriftStatus.IN_SYNC,
        captured_exclusions=[],
    )
    not_ready_reg = build_builtin_check_registry(
        BuiltinCheckInputs(
            candidate_contract_path="contracts/orders.yaml",
            readiness_service=ReadinessService((_StubProbe(ready=False),)),
            readiness_platform="databricks",
            readiness_runtime_target="main.sales",
            reconciliation_service=recon_stub,  # type: ignore[arg-type]
            system_column_exclusions=exclusions,
        )
    )
    not_ready_batch = VerificationService(registry=not_ready_reg).evaluate(
        input_bindings=_binding(),
        check_ids=["runtime.readiness", "runtime.reconcile"],
    ).batch
    assert not_ready_batch.short_circuited_at_tier is CheckTier.L1_LOCAL_EXEC
    assert not_ready_batch.results[0].outcome is CheckOutcome.FAIL
    assert not_ready_batch.results[0].failure_class is CheckFailureClass.ENVIRONMENT_PRECONDITION
    assert not_ready_batch.results[1].outcome is CheckOutcome.SKIPPED
    assert recon_stub.captured_exclusions == []

    # Ready L1 proceeds to L2 reconcile and forwards SystemColumnExclusionPolicy intact
    for drift_status, expected_outcome in (
        (RuntimeDriftStatus.IN_SYNC, CheckOutcome.PASS),
        (RuntimeDriftStatus.DRIFT, CheckOutcome.FAIL),
        (RuntimeDriftStatus.INDETERMINATE, CheckOutcome.INDETERMINATE),
    ):
        stub = _StubReconciliationService(status=drift_status, captured_exclusions=[])
        reg = build_builtin_check_registry(
            BuiltinCheckInputs(
                candidate_contract_path="contracts/orders.yaml",
                readiness_service=ReadinessService((_StubProbe(ready=True),)),
                readiness_platform="databricks",
                readiness_runtime_target="main.sales",
                reconciliation_service=stub,  # type: ignore[arg-type]
                system_column_exclusions=exclusions,
            )
        )
        batch = VerificationService(registry=reg).evaluate(
            input_bindings=_binding(),
            check_ids=["runtime.readiness", "runtime.reconcile"],
        ).batch
        assert batch.results[0].outcome is CheckOutcome.PASS
        assert batch.results[1].outcome is expected_outcome
        if expected_outcome is not CheckOutcome.PASS:
            assert batch.results[1].failure_class is CheckFailureClass.RUNTIME_SCHEMA_DRIFT
        assert stub.captured_exclusions == [exclusions]


def test_governance_dual_baseline_builtin_check_integrates_freshness_and_non_weakening() -> None:
    workflow = ReleaseWorkflowService()
    prev = _governed_contract(version="1.0.0")
    prev.name = "Orders prev"
    bundle = workflow.assess(
        prev,
        _governed_contract(version="1.0.0"),
        base_revision_ref="git:prev",
        candidate_revision_ref="git:prod-1",
    )
    prod_release = ReleaseFinalizer().finalize(bundle)

    # Fresh converged dual-baseline PASS
    reg_ok = build_builtin_check_registry(
        BuiltinCheckInputs(
            candidate_contract=_governed_contract(
                version=prod_release.contract_version,
                include_extra_optional_col=True,
            ),
            main_contract=prod_release.to_contract(),
            main_revision_ref="git:main-100",
            prior_prod_release=prod_release,
            prod_deployment_evidence=ProdDeploymentEvidence(
                release_id=prod_release.contract_release_id,
                deployment_status="SUCCEEDED",
                reconciliation_status=RuntimeDriftStatus.IN_SYNC,
            ),
            freshness_main_revision_ref="git:main-100",
            freshness_prod_release_id=prod_release.contract_release_id,
        )
    )
    res_ok = VerificationService(registry=reg_ok).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.dual_baseline"],
    ).batch.results[0]
    assert res_ok.outcome is CheckOutcome.PASS
    assert res_ok.evidence["main_revision_ref"] == "git:main-100"
    assert res_ok.evidence["prod_release_id"] == prod_release.contract_release_id

    # Stale main baseline fails closed
    reg_stale = build_builtin_check_registry(
        BuiltinCheckInputs(
            candidate_contract=_governed_contract(
                version=prod_release.contract_version,
                include_extra_optional_col=True,
            ),
            main_contract=prod_release.to_contract(),
            main_revision_ref="git:main-100",
            prior_prod_release=prod_release,
            prod_deployment_evidence=ProdDeploymentEvidence(
                release_id=prod_release.contract_release_id,
                deployment_status="SUCCEEDED",
                reconciliation_status=RuntimeDriftStatus.IN_SYNC,
            ),
            freshness_main_revision_ref="git:main-999-moved",
            freshness_prod_release_id=prod_release.contract_release_id,
        )
    )
    res_stale = VerificationService(registry=reg_stale).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.dual_baseline"],
    ).batch.results[0]
    assert res_stale.outcome is CheckOutcome.BLOCK
    assert res_stale.failure_class is CheckFailureClass.GOVERNANCE_POLICY


def test_governance_policy_preserves_all_non_weakening_violations_without_dropping() -> None:
    """Simultaneous REQUIRED_RELAXED + PHYSICAL_TYPE_NARROWED + PROPERTY_REMOVED must all be reported."""
    base = _governed_contract()
    mutated = _governed_contract(amount_required=False)
    # Also narrow order_id physicalType and remove order_status property
    orders_schema = mutated.schema_[0]
    assert orders_schema.properties is not None
    orders_schema.properties[0].physicalType = "varchar(16)"
    orders_schema.properties = [
        p for p in orders_schema.properties if p.name != "order_status"
    ]

    registry = build_builtin_check_registry(
        BuiltinCheckInputs(base_contract=base, candidate_contract=mutated)
    )
    res = VerificationService(registry=registry).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.policy"],
    ).batch.results[0]

    assert res.outcome is CheckOutcome.BLOCK
    assert res.failure_class is CheckFailureClass.NON_WEAKENING_VIOLATION
    pointer_rules = {p.rule_id for p in res.feedback_summary.pointers}
    assert "REQUIRED_RELAXED" in pointer_rules
    assert "PHYSICAL_TYPE_NARROWED" in pointer_rules
    assert "PROPERTY_REMOVED" in pointer_rules


def test_dual_baseline_non_weakening_still_attaches_concurrent_freshness_and_convergence_issues() -> None:
    workflow = ReleaseWorkflowService()
    prev = _governed_contract(version="1.0.0")
    prev.name = "Orders prev"
    bundle = workflow.assess(
        prev,
        _governed_contract(version="1.0.0"),
        base_revision_ref="git:prev",
        candidate_revision_ref="git:prod-1",
    )
    prod_release = ReleaseFinalizer().finalize(bundle)

    # Candidate weakens quality rule AND Prod deployment is unconverged AND main is stale
    reg = build_builtin_check_registry(
        BuiltinCheckInputs(
            candidate_contract=_governed_contract(
                version=prod_release.contract_version,
                quality_rules=[],
            ),
            main_contract=prod_release.to_contract(),
            main_revision_ref="git:main-100",
            prior_prod_release=prod_release,
            prod_deployment_evidence=ProdDeploymentEvidence(
                release_id=prod_release.contract_release_id,
                deployment_status="SUCCEEDED",
                reconciliation_status=RuntimeDriftStatus.DRIFT,
            ),
            freshness_main_revision_ref="git:main-999-moved",
            freshness_prod_release_id=prod_release.contract_release_id,
        )
    )
    res = VerificationService(registry=reg).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.dual_baseline"],
    ).batch.results[0]

    assert res.outcome is CheckOutcome.BLOCK
    assert res.failure_class is CheckFailureClass.NON_WEAKENING_VIOLATION
    pointer_rules = {p.rule_id for p in res.feedback_summary.pointers}
    assert "QUALITY_RULE_REMOVED" in pointer_rules
    assert "PROD_DEPLOYMENT_NOT_CONVERGED" in pointer_rules
    assert "STALE_MAIN_BASELINE" in pointer_rules


def test_dual_baseline_ordinary_block_preserves_baseline_decision_reason_pointers() -> None:
    """P1: when dual-baseline fails with ordinary baseline BLOCK (e.g. manual version edit), pointers must be populated."""
    workflow = ReleaseWorkflowService()
    prev = _governed_contract(version="1.0.0")
    prev.name = "Orders prev"
    prod_release = ReleaseFinalizer().finalize(
        workflow.assess(
            prev,
            _governed_contract(version="1.0.0"),
            base_revision_ref="git:prev",
            candidate_revision_ref="git:prod-1",
        )
    )
    # Candidate manually bumps version (triggers CONTRACT_VERSION_MANUALLY_CHANGED -> BLOCK, not non-weakening)
    tampered_version = _governed_contract(version="9.9.9")

    reg = build_builtin_check_registry(
        BuiltinCheckInputs(
            candidate_contract=tampered_version,
            main_contract=prod_release.to_contract(),
            main_revision_ref="git:main-100",
            prior_prod_release=prod_release,
            prod_deployment_evidence=ProdDeploymentEvidence(
                release_id=prod_release.contract_release_id,
                deployment_status="SUCCEEDED",
                reconciliation_status=RuntimeDriftStatus.IN_SYNC,
            ),
        )
    )
    res = VerificationService(registry=reg).evaluate(
        input_bindings=_binding(),
        check_ids=["governance.dual_baseline"],
    ).batch.results[0]

    assert res.outcome is CheckOutcome.BLOCK
    assert res.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    pointer_rules = {p.rule_id for p in res.feedback_summary.pointers}
    assert "CONTRACT_VERSION_MANUALLY_CHANGED" in pointer_rules


def test_source_recon_builtin_check_short_circuits_l2_and_blocks_mandatory_unsupported() -> None:
    from semapact.verification import (
        ComparisonMode,
        ControlTotalExpectation,
        ControlTotalMetricType,
        ControlTotalsContract,
        MetricObservation,
    )

    ct_contract = ControlTotalsContract(
        contract_id="orders-dp",
        target_asset="orders_view",
        data_slice="2026-12-01..2026-12-07",
        expectations=(
            ControlTotalExpectation(
                expectation_id="row_count",
                metric_type=ControlTotalMetricType.ROW_COUNT,
                comparison=ComparisonMode.EXACT,
                expected_value=10.0,
            ),
        ),
    )

    class _MismatchReader:
        driver_name = "stub"
        supported_metrics = frozenset(ControlTotalMetricType)

        def read_target_metric(self, contract: Any, expectation: Any) -> MetricObservation:
            return MetricObservation(
                value=20.0,
                observation_fingerprint="sha256:" + "c" * 64,
                driver_name="stub",
            )

        def read_reference_metric(self, contract: Any, expectation: Any) -> MetricObservation:
            raise AssertionError("not used")

    recon_stub = _StubReconciliationService(status=RuntimeDriftStatus.IN_SYNC, captured_exclusions=[])
    reg_fail = build_builtin_check_registry(
        BuiltinCheckInputs(
            candidate_contract_path="contracts/orders.yaml",
            control_totals_contract=ct_contract,
            control_totals_reader=_MismatchReader(),
            reconciliation_service=recon_stub,  # type: ignore[arg-type]
        )
    )
    batch_fail = VerificationService(registry=reg_fail).evaluate(
        input_bindings=_binding(),
        check_ids=["source.recon", "runtime.reconcile"],
    ).batch
    assert batch_fail.short_circuited_at_tier is CheckTier.L1_LOCAL_EXEC
    assert batch_fail.results[0].outcome is CheckOutcome.FAIL
    assert batch_fail.results[0].failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
    assert batch_fail.results[1].outcome is CheckOutcome.SKIPPED
    assert recon_stub.captured_exclusions == []

    # Mandatory with no reader -> BLOCK + UNSUPPORTED_MANDATORY_CHECK (never PASS)
    reg_mandatory = build_builtin_check_registry(
        BuiltinCheckInputs(
            control_totals_contract=ct_contract,
            control_totals_reader=None,
            source_recon_mandatory=True,
        )
    )
    res_block = VerificationService(registry=reg_mandatory).evaluate(
        input_bindings=_binding(),
        check_ids=["source.recon"],
    ).batch.results[0]
    assert res_block.outcome is CheckOutcome.BLOCK
    assert res_block.failure_class is CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK


def _governed_contract_for_id(contract_id: str, *, version: str = "1.0.0") -> OpenDataContractStandard:
    contract = _governed_contract(version=version)
    return contract.model_copy(update={"id": contract_id}, deep=True)


def test_builtin_checks_block_cross_contract_binding_mismatch() -> None:
    """Every contract-bearing built-in check must fail closed on contract_id mismatch."""
    binding = _binding()  # contract_id="orders-dp"
    wrong_contract = _governed_contract_for_id("payments-dp")
    right_contract = _governed_contract_for_id("orders-dp")

    # 1. odcs.lint
    lint_res = VerificationService(
        registry=build_builtin_check_registry(
            BuiltinCheckInputs(candidate_contract=wrong_contract)
        )
    ).evaluate(input_bindings=binding, check_ids=["odcs.lint"]).batch.results[0]
    assert lint_res.outcome is CheckOutcome.BLOCK
    assert lint_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    assert any(p.rule_id == "CONTRACT_BINDING_MISMATCH" for p in lint_res.feedback_summary.pointers)

    # 2. governance.policy: candidate != binding, base != binding, and both wrong != binding
    for base_c, cand_c in (
        (right_contract, wrong_contract),
        (wrong_contract, right_contract),
        (wrong_contract, wrong_contract),
    ):
        pol_res = VerificationService(
            registry=build_builtin_check_registry(
                BuiltinCheckInputs(base_contract=base_c, candidate_contract=cand_c)
            )
        ).evaluate(input_bindings=binding, check_ids=["governance.policy"]).batch.results[0]
        assert pol_res.outcome is CheckOutcome.BLOCK
        assert pol_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY
        assert any(
            p.rule_id == "CONTRACT_BINDING_MISMATCH"
            for p in pol_res.feedback_summary.pointers
        )

    # 3. governance.dual_baseline (even when main and candidate match each other on wrong ID)
    dual_res = VerificationService(
        registry=build_builtin_check_registry(
            BuiltinCheckInputs(
                candidate_contract=wrong_contract,
                main_contract=wrong_contract,
                main_revision_ref="git:main-100",
                initial_release=True,
                prod_history_verified_empty=True,
            )
        )
    ).evaluate(input_bindings=binding, check_ids=["governance.dual_baseline"]).batch.results[0]
    assert dual_res.outcome is CheckOutcome.BLOCK
    assert dual_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    assert any(p.rule_id == "CONTRACT_BINDING_MISMATCH" for p in dual_res.feedback_summary.pointers)

    # 4. dq.datacontract must fail closed BEFORE invoking L2 runner
    class _ForbiddenRunner:
        def __init__(self, **_kwargs: Any) -> None:
            raise AssertionError("L2 DQ runner must not run on contract_id binding mismatch")

        def test(self) -> Any:
            raise AssertionError("unreachable")

    dq_res = VerificationService(
        registry=build_builtin_check_registry(
            BuiltinCheckInputs(
                candidate_contract=wrong_contract,
                dq_version_getter=lambda: "1.2.12",
                dq_datacontract_cls=_ForbiddenRunner,
            )
        )
    ).evaluate(input_bindings=binding, check_ids=["dq.datacontract"]).batch.results[0]
    assert dq_res.outcome is CheckOutcome.BLOCK
    assert dq_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    assert any(p.rule_id == "CONTRACT_BINDING_MISMATCH" for p in dq_res.feedback_summary.pointers)

    # 5a. runtime.reconcile: observation result contract_id mismatch -> BLOCK (never PASS)
    class _WrongIdReconService(_StubReconciliationService):
        def reconcile(self, **kwargs: Any) -> RuntimeReconciliation:
            base = super().reconcile(**kwargs)
            wrong_result = base.result.model_copy(update={"contract_id": "payments-dp"})
            return RuntimeReconciliation(
                platform=base.platform,
                runtime_target=base.runtime_target,
                runtime_source=base.runtime_source,
                server_name=base.server_name,
                bindings=base.bindings,
                result=wrong_result,
                status=base.status,
            )

    recon_obs_res = VerificationService(
        registry=build_builtin_check_registry(
            BuiltinCheckInputs(
                candidate_contract_path="contracts/payments.yaml",
                reconciliation_service=_WrongIdReconService(  # type: ignore[arg-type]
                    status=RuntimeDriftStatus.IN_SYNC,
                    captured_exclusions=[],
                ),
            )
        )
    ).evaluate(input_bindings=binding, check_ids=["runtime.reconcile"]).batch.results[0]
    assert recon_obs_res.outcome is CheckOutcome.BLOCK
    assert recon_obs_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    assert any(
        p.rule_id == "CONTRACT_BINDING_MISMATCH"
        for p in recon_obs_res.feedback_summary.pointers
    )

    # 5b. runtime.reconcile: in-memory candidate_contract mismatch blocks before calling service
    class _NeverCallReconService:
        def reconcile(self, **_kwargs: Any) -> RuntimeReconciliation:
            raise AssertionError("reconcile() must not run when candidate_contract.id mismatches")

    recon_pre_res = VerificationService(
        registry=build_builtin_check_registry(
            BuiltinCheckInputs(
                candidate_contract=wrong_contract,
                candidate_contract_path="contracts/payments.yaml",
                reconciliation_service=_NeverCallReconService(),  # type: ignore[arg-type]
            )
        )
    ).evaluate(input_bindings=binding, check_ids=["runtime.reconcile"]).batch.results[0]
    assert recon_pre_res.outcome is CheckOutcome.BLOCK
    assert recon_pre_res.failure_class is CheckFailureClass.GOVERNANCE_POLICY
    assert any(
        p.rule_id == "CONTRACT_BINDING_MISMATCH"
        for p in recon_pre_res.feedback_summary.pointers
    )


def test_dq_datacontract_blocks_cross_data_slice_replay() -> None:
    """dq.datacontract must block before L2 execution when cfg.data_slice != input_bindings.data_slice."""
    from semapact.verification import DataContractDQConfig

    binding = _binding()  # data_slice="2026-12-01..2026-12-07"
    contract = _governed_contract()

    class _ForbiddenRunner:
        def __init__(self, **_kwargs: Any) -> None:
            raise AssertionError("L2 DQ runner must not run on data_slice mismatch")

        def test(self) -> Any:
            raise AssertionError("unreachable")

    mismatch_res = VerificationService(
        registry=build_builtin_check_registry(
            BuiltinCheckInputs(
                candidate_contract=contract,
                dq_config=DataContractDQConfig(data_slice="2026-11-01..2026-11-07"),
                dq_version_getter=lambda: "1.2.12",
                dq_datacontract_cls=_ForbiddenRunner,
            )
        )
    ).evaluate(input_bindings=binding, check_ids=["dq.datacontract"]).batch.results[0]
    assert mismatch_res.outcome is CheckOutcome.BLOCK
    assert mismatch_res.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
    assert any(
        p.rule_id == "DQ_DATA_SLICE_MISMATCH"
        for p in mismatch_res.feedback_summary.pointers
    )

    @dataclass
    class _PassCheck:
        name: str = "nullValues"
        result: str = "passed"
        category: str = "quality"
        type: str = "quality"
        model: str = "orders"
        field: str = "amount"
        qualityId: str = "q-amount-nulls"

    @dataclass
    class _PassRun:
        result: str = "passed"
        checks: list[Any] = None  # type: ignore[assignment]
        dataContractId: str = "orders-dp"
        dataContractVersion: str = "1.0.0"

        def __post_init__(self) -> None:
            if self.checks is None:
                self.checks = [_PassCheck()]

    class _PassingRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def test(self) -> _PassRun:
            return _PassRun()

    # Matching slice or unset slice proceeds cleanly
    for dq_slice in ("2026-12-01..2026-12-07", None):
        ok_res = VerificationService(
            registry=build_builtin_check_registry(
                BuiltinCheckInputs(
                    candidate_contract=contract,
                    dq_config=DataContractDQConfig(data_slice=dq_slice),
                    dq_version_getter=lambda: "1.2.12",
                    dq_datacontract_cls=_PassingRunner,
                )
            )
        ).evaluate(input_bindings=binding, check_ids=["dq.datacontract"]).batch.results[0]
        assert ok_res.outcome is CheckOutcome.PASS
