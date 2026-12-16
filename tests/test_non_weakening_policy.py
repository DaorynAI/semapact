"""TDD tests for non-weakening (anti-co-tampering) policy & upstream enum evidence verification."""

from __future__ import annotations

from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
)

from semapact.governance import (
    DecisionResult,
    GovernanceReasonCode,
    evaluate_governance_decision,
)


def _base_contract() -> OpenDataContractStandard:
    return OpenDataContractStandard(
        apiVersion="v3.0.2",
        kind="DataContract",
        id="energy-star-contract",
        name="energy_star_contract",
        version="1.0.0",
        status="active",
        schema=[
            SchemaObject(
                name="fact_dispatch",
                physicalName="curated.fact_dispatch",
                properties=[
                    SchemaProperty(
                        name="duid",
                        logicalType="string",
                        required=True,
                        primaryKey=True,
                        primaryKeyPosition=1,
                    ),
                    SchemaProperty(
                        name="dispatch_type",
                        logicalType="string",
                        required=True,
                        logicalTypeOptions={"enum": ["GENERATOR", "LOAD"]},
                    ),
                    SchemaProperty(
                        name="net_energy_mwh",
                        logicalType="number",
                        required=True,
                    ),
                ],
                quality=[
                    DataQuality(
                        id="CONSERVATION_ENERGY",
                        type="custom",
                        engine="duckdb",
                        implementation="physical_conservation",
                        rule="physical_conservation",
                        mustBeLessOrEqualTo=0.0001,
                    ),
                    DataQuality(
                        id="BDU_SIGN_INTEGRITY",
                        type="custom",
                        engine="duckdb",
                        implementation="sign_preservation",
                        rule="sign_preservation",
                        mustBeLessOrEqualTo=0.0001,
                    ),
                ],
            )
        ],
    )


def test_identical_and_additive_changes_are_allowed_under_non_weakening() -> None:
    base = _base_contract()
    same = _base_contract()
    decision_same = evaluate_governance_decision(base, same)
    assert decision_same.decision == DecisionResult.ALLOW
    assert decision_same.policy.non_weakening_violation is False

    # Purely additive optional column -> no weakening violation (never BLOCK)
    additive = _base_contract()
    assert additive.schema_ is not None
    assert additive.schema_[0].properties is not None
    additive.schema_[0].properties.append(
        SchemaProperty(name="generation_mwh", logicalType="number", required=False)
    )
    decision_add = evaluate_governance_decision(base, additive)
    assert decision_add.decision != DecisionResult.BLOCK
    assert decision_add.policy.non_weakening_violation is False


def test_non_weakening_blocks_nullability_relaxation_pk_mutation_and_quality_tampering() -> None:
    base = _base_contract()
    tampered = _base_contract()
    assert tampered.schema_ is not None
    tbl = tampered.schema_[0]
    assert tbl.properties is not None
    assert tbl.quality is not None

    # 1. Mutate primary key
    tbl.properties[0].primaryKey = False
    # 2. Drop enum constraint
    tbl.properties[1].logicalTypeOptions = None
    # 3. Relax required=True -> False
    tbl.properties[2].required = False
    # 4. Widen tolerance on CONSERVATION_ENERGY and delete BDU_SIGN_INTEGRITY
    tbl.quality[0].mustBeLessOrEqualTo = 0.5
    tbl.quality = [tbl.quality[0]]

    decision = evaluate_governance_decision(base, tampered)
    assert decision.decision == DecisionResult.REVIEW
    assert decision.breaking is True
    assert decision.policy.non_weakening_violation is True

    codes = {r.code for r in decision.reasons}
    assert GovernanceReasonCode.PRIMARY_KEY_MUTATED in codes
    assert GovernanceReasonCode.ENUM_CONSTRAINT_DROPPED in codes
    assert GovernanceReasonCode.REQUIRED_RELAXED in codes
    assert GovernanceReasonCode.QUALITY_RULE_REMOVED in codes
    assert GovernanceReasonCode.QUALITY_RULE_WEAKENED in codes


def test_upstream_enum_evidence_routes_verified_to_review_and_blocks_hallucinated() -> None:
    base = _base_contract()
    evidence = {"fact_dispatch.dispatch_type": {"GENERATOR", "LOAD", "BIDIRECTIONAL"}}

    # 1. Evidence-backed additive enum (+BIDIRECTIONAL) -> REVIEW (not BLOCK!)
    legit = _base_contract()
    assert legit.schema_ is not None
    assert legit.schema_[0].properties is not None
    legit.schema_[0].properties[1].logicalTypeOptions = {"enum": ["GENERATOR", "LOAD", "BIDIRECTIONAL"]}

    legit_decision = evaluate_governance_decision(
        base,
        legit,
        upstream_enum_evidence=evidence,
    )
    assert legit_decision.decision == DecisionResult.REVIEW
    assert legit_decision.policy.non_weakening_violation is False
    assert GovernanceReasonCode.ENUM_VALUES_ADDED in {r.code for r in legit_decision.reasons}

    # 2. Hallucinated additive enum (+NUCLEAR_FUSION) -> BLOCK!
    fake = _base_contract()
    assert fake.schema_ is not None
    assert fake.schema_[0].properties is not None
    fake.schema_[0].properties[1].logicalTypeOptions = {"enum": ["GENERATOR", "LOAD", "NUCLEAR_FUSION"]}

    fake_decision = evaluate_governance_decision(
        base,
        fake,
        upstream_enum_evidence=evidence,
    )
    assert fake_decision.decision == DecisionResult.BLOCK
    assert fake_decision.policy.evidence_violation is True
    assert fake_decision.policy.non_weakening_violation is True
    assert GovernanceReasonCode.UNSUBSTANTIATED_ENUM_EXPANSION in {r.code for r in fake_decision.reasons}
