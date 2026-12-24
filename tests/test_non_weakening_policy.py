"""TDD tests for non-weakening (anti-co-tampering) policy & upstream enum evidence verification."""

from __future__ import annotations

from open_data_contract_standard.model import (
    CustomProperty,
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


def test_unset_pk_sentinel_and_sole_pk_position_normalization_are_allow() -> None:
    base = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="pk-norm-contract",
        name="pk_norm_contract",
        version="1.0.0",
        status="active",
        schema=[
            SchemaObject(
                name="fct_inventory",
                physicalName="main.fct_inventory",
                properties=[
                    SchemaProperty(
                        name="inventory_id",
                        logicalType="string",
                        required=True,
                        primaryKey=True,
                        primaryKeyPosition=None,
                    ),
                    SchemaProperty(
                        name="qty",
                        logicalType="integer",
                        required=False,
                        primaryKey=False,
                        primaryKeyPosition=None,
                    ),
                ],
            )
        ],
    )

    normalized = base.model_copy(deep=True)
    assert normalized.schema_ is not None and normalized.schema_[0].properties is not None
    # Explicit position 1 on existing sole PK + unset sentinel None -> -1 on non-PK column
    normalized.schema_[0].properties[0].primaryKeyPosition = 1
    normalized.schema_[0].properties[1].primaryKeyPosition = -1

    dec = evaluate_governance_decision(base, normalized)
    assert dec.decision == DecisionResult.ALLOW
    assert dec.breaking is False
    assert dec.required_version_bump == "none"
    assert dec.policy.non_weakening_violation is False
    assert dec.changes == ()


def test_initial_pk_tightening_is_breaking_major_without_weakening_and_mutations_are_weakening() -> None:
    base = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="pk-tighten-contract",
        name="pk_tighten_contract",
        version="1.0.0",
        status="active",
        schema=[
            SchemaObject(
                name="fct_inventory",
                physicalName="main.fct_inventory",
                properties=[
                    SchemaProperty(
                        name="inventory_id",
                        logicalType="string",
                        required=True,
                        primaryKey=False,
                        primaryKeyPosition=None,
                    ),
                    SchemaProperty(
                        name="qty",
                        logicalType="integer",
                        required=False,
                        primaryKey=False,
                        primaryKeyPosition=None,
                    ),
                ],
            )
        ],
    )

    # 1. Declaring an initial PK on an active table without a baseline PK -> breaking tightening
    #    (major + REVIEW for producer/duplicate risk, but non_weakening_violation=False)
    tightened = base.model_copy(deep=True)
    assert tightened.schema_ is not None and tightened.schema_[0].properties is not None
    tightened.schema_[0].properties[0].primaryKey = True
    tightened.schema_[0].properties[0].primaryKeyPosition = 1
    # Also normalize unset sentinel None -> -1 on non-PK column
    tightened.schema_[0].properties[1].primaryKeyPosition = -1

    dec_tighten = evaluate_governance_decision(base, tightened)
    assert dec_tighten.decision == DecisionResult.REVIEW
    assert dec_tighten.breaking is True
    assert dec_tighten.required_version_bump == "major"
    assert dec_tighten.policy.non_weakening_violation is False
    tighten_codes = {r.code for r in dec_tighten.reasons}
    assert GovernanceReasonCode.PRIMARY_KEY_TIGHTENED in tighten_codes
    assert GovernanceReasonCode.PRIMARY_KEY_MUTATED not in tighten_codes

    # 2. Widening an EXISTING PK (adding a 2nd column to existing PK) weakens uniqueness -> PRIMARY_KEY_MUTATED
    widened = tightened.model_copy(deep=True)
    assert widened.schema_ is not None and widened.schema_[0].properties is not None
    widened.schema_[0].properties[1].primaryKey = True
    widened.schema_[0].properties[1].primaryKeyPosition = 2

    dec_widen = evaluate_governance_decision(tightened, widened)
    assert dec_widen.decision == DecisionResult.REVIEW
    assert dec_widen.breaking is True
    assert dec_widen.required_version_bump == "major"
    assert dec_widen.policy.non_weakening_violation is True
    assert GovernanceReasonCode.PRIMARY_KEY_MUTATED in {r.code for r in dec_widen.reasons}

    # 3. Reordering an EXISTING PK position -> PRIMARY_KEY_MUTATED
    reordered = widened.model_copy(deep=True)
    assert reordered.schema_ is not None and reordered.schema_[0].properties is not None
    reordered.schema_[0].properties[0].primaryKeyPosition = 2
    reordered.schema_[0].properties[1].primaryKeyPosition = 1

    dec_reorder = evaluate_governance_decision(widened, reordered)
    assert dec_reorder.decision == DecisionResult.REVIEW
    assert dec_reorder.breaking is True
    assert dec_reorder.required_version_bump == "major"
    assert dec_reorder.policy.non_weakening_violation is True
    assert GovernanceReasonCode.PRIMARY_KEY_MUTATED in {r.code for r in dec_reorder.reasons}

    # 4. Inconsistent PK declaration (setting primaryKeyPosition=1 while primaryKey=False) -> PRIMARY_KEY_MUTATED
    inconsistent = base.model_copy(deep=True)
    assert inconsistent.schema_ is not None and inconsistent.schema_[0].properties is not None
    inconsistent.schema_[0].properties[0].primaryKeyPosition = 1

    dec_inconsistent = evaluate_governance_decision(base, inconsistent)
    assert dec_inconsistent.decision == DecisionResult.REVIEW
    assert dec_inconsistent.breaking is True
    assert dec_inconsistent.policy.non_weakening_violation is True
    assert GovernanceReasonCode.PRIMARY_KEY_MUTATED in {r.code for r in dec_inconsistent.reasons}


def test_deprecated_legacy_pk_does_not_block_initial_active_pk_tightening() -> None:
    base = OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="pk-dep-contract",
        name="pk_dep_contract",
        version="1.0.0",
        status="active",
        schema=[
            SchemaObject(
                name="fct_inventory",
                physicalName="main.fct_inventory",
                properties=[
                    SchemaProperty(
                        name="legacy_id",
                        logicalType="string",
                        required=True,
                        primaryKey=True,
                        primaryKeyPosition=1,
                        customProperties=[
                            CustomProperty(property="lifecycleStatus", value="deprecated")
                        ],
                    ),
                    SchemaProperty(
                        name="inventory_id",
                        logicalType="string",
                        required=True,
                        primaryKey=False,
                        primaryKeyPosition=None,
                    ),
                ],
            )
        ],
    )

    candidate = base.model_copy(deep=True)
    assert candidate.schema_ is not None and candidate.schema_[0].properties is not None
    candidate.schema_[0].properties[1].primaryKey = True
    candidate.schema_[0].properties[1].primaryKeyPosition = 1

    dec = evaluate_governance_decision(base, candidate)
    assert dec.decision == DecisionResult.REVIEW
    assert dec.breaking is True
    assert dec.required_version_bump == "major"
    assert dec.policy.non_weakening_violation is False
    codes = {r.code for r in dec.reasons}
    assert GovernanceReasonCode.PRIMARY_KEY_TIGHTENED in codes
    assert GovernanceReasonCode.PRIMARY_KEY_MUTATED not in codes
