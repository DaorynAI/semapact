"""Pure domain evaluation for Dual-Baseline governance (protected main + prior Prod release).

Evaluates the exact same candidate ODCS contract against:
1. Protected ``main`` baseline (pinned by exact ``main_revision_ref``), and
2. Authoritative prior Prod ``ContractRelease`` baseline (pinned by exact
   ``release_id``, ``revision_ref``, and confirmed Prod deployment convergence).

Fail-closed guarantees:
- First-release requires explicit ``initial_release=True`` AND confirmed empty
  release history (``prod_history_verified_empty=True``); lookup errors or missing
  baselines never silently degrade into first-release.
- Publication vs Prod deployment divergence (failed Prod deployment, unconverged
  runtime drift/indeterminate status, or ledger-vs-runtime release conflict) blocks
  fail-closed with stable machine-readable reason codes.
- Pre-publish freshness recheck rejects stale ``main`` or Prod baselines.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from enum import Enum
from typing import Literal, Protocol, TypeVar, runtime_checkable

from open_data_contract_standard.model import OpenDataContractStandard
from pydantic import Field, field_validator

from semapact.governance.evaluator import evaluate_governance_decision
from semapact.governance.models import (
    DecisionResult,
    GovernanceDecision,
    GovernanceModel,
)
from semapact.lifecycle.merge_engine import MergeConflict
from semapact.reconciliation.status import RuntimeDriftStatus
from semapact.utils.deterministic import deterministic_uuid5
from semapact.versioning import parse_semver_key

SEMAPACT_DUAL_BASELINE_NAMESPACE = uuid.UUID("7249f036-5e2a-4d5e-b5a1-7e5c627a2c8a")


@runtime_checkable
class PriorProdReleaseRef(Protocol):
    """Structural contract satisfied by finalized ``ContractRelease`` artifacts."""

    @property
    def contract_release_id(self) -> str: ...

    @property
    def contract_id(self) -> str: ...

    @property
    def contract_version(self) -> str: ...

    @property
    def source_revision_ref(self) -> str: ...

    def to_contract(self) -> OpenDataContractStandard: ...


_TRelease = TypeVar("_TRelease", bound=PriorProdReleaseRef)


def select_latest_contract_release(
    releases: Sequence[_TRelease],
) -> _TRelease | None:
    """Select the single highest semantic-version ContractRelease, fail-closed.

    Orders strictly by canonical semantic version via ``semapact.versioning`` rather
    than storage/UUID ordering. Raises ``ValueError`` if any release carries an
    unparseable semantic version or if multiple distinct releases share the highest
    semantic version.
    """
    if not releases:
        return None

    best_key: tuple[int, int, int] | None = None
    best_releases: dict[str, _TRelease] = {}

    for release in releases:
        key = parse_semver_key(release.contract_version)
        if best_key is None or key > best_key:
            best_key = key
            best_releases = {release.contract_release_id: release}
        elif key == best_key:
            best_releases[release.contract_release_id] = release

    if len(best_releases) > 1:
        ids = ", ".join(sorted(best_releases))
        version_str = ".".join(str(part) for part in (best_key or ()))
        raise ValueError(
            f"Ambiguous latest Prod ContractRelease for version '{version_str}': "
            f"multiple releases found ({ids})"
        )

    return next(iter(best_releases.values()))


class BaselineKind(str, Enum):
    """Authoritative governance baseline role in a dual-baseline evaluation."""

    PROTECTED_MAIN = "PROTECTED_MAIN"
    PRIOR_PROD_RELEASE = "PRIOR_PROD_RELEASE"


class DualBaselineReasonCode(str, Enum):
    """Stable machine-readable reason codes for dual-baseline fail-closed conditions."""

    MAIN_BASELINE_MISSING = "MAIN_BASELINE_MISSING"
    PROD_BASELINE_MISSING = "PROD_BASELINE_MISSING"
    PROD_BASELINE_LOOKUP_FAILED = "PROD_BASELINE_LOOKUP_FAILED"
    FIRST_RELEASE_UNCONFIRMED = "FIRST_RELEASE_UNCONFIRMED"
    INITIAL_RELEASE_CONFLICT = "INITIAL_RELEASE_CONFLICT"
    BASELINE_CONTRACT_ID_MISMATCH = "BASELINE_CONTRACT_ID_MISMATCH"
    PROD_DEPLOYMENT_EVIDENCE_MISSING = "PROD_DEPLOYMENT_EVIDENCE_MISSING"
    PROD_DEPLOYMENT_FAILED = "PROD_DEPLOYMENT_FAILED"
    PROD_DEPLOYMENT_NOT_CONVERGED = "PROD_DEPLOYMENT_NOT_CONVERGED"
    PROD_PUBLICATION_DEPLOYMENT_DIVERGENCE = "PROD_PUBLICATION_DEPLOYMENT_DIVERGENCE"
    PROD_RUNTIME_LEDGER_CONFLICT = "PROD_RUNTIME_LEDGER_CONFLICT"
    STALE_MAIN_BASELINE = "STALE_MAIN_BASELINE"
    STALE_PROD_BASELINE = "STALE_PROD_BASELINE"


class DualBaselineIssue(GovernanceModel):
    """One deterministic fail-closed diagnostic emitted by dual-baseline evaluation."""

    code: DualBaselineReasonCode
    message: str
    baseline: BaselineKind | None = None

    @field_validator("message")
    @classmethod
    def _require_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("DualBaselineIssue.message must not be empty")
        return cleaned


class ProdDeploymentEvidence(GovernanceModel):
    """Observed Prod deployment and convergence proof for the prior Prod release."""

    release_id: str
    deployment_status: Literal["SUCCEEDED", "FAILED"]
    reconciliation_status: RuntimeDriftStatus | None = None
    runtime_release_id: str | None = None

    @field_validator("release_id")
    @classmethod
    def _require_release_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("ProdDeploymentEvidence.release_id must not be empty")
        return cleaned

    @field_validator("runtime_release_id")
    @classmethod
    def _normalize_runtime_release_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class BaselineEvaluationRecord(GovernanceModel):
    """Immutable record pairing one exact baseline identity with its GovernanceDecision."""

    baseline_kind: BaselineKind
    revision_ref: str
    release_id: str | None = None
    contract_version: str | None = None
    decision: GovernanceDecision

    @field_validator("revision_ref")
    @classmethod
    def _require_revision_ref(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("BaselineEvaluationRecord.revision_ref must not be empty")
        return cleaned

    @field_validator("release_id", "contract_version")
    @classmethod
    def _normalize_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class DualBaselineAssessment(GovernanceModel):
    """Authoritative, immutable dual-baseline governance evaluation result."""

    assessment_id: str
    contract_id: str
    candidate_revision_ref: str
    main_baseline: BaselineEvaluationRecord | None = None
    prod_baseline: BaselineEvaluationRecord | None = None
    prod_deployment_evidence: ProdDeploymentEvidence | None = None
    is_first_release: bool = Field(strict=True)
    decision: DecisionResult
    non_weakening_violation: bool = Field(strict=True)
    issues: tuple[DualBaselineIssue, ...] = ()

    @field_validator("assessment_id", "contract_id", "candidate_revision_ref")
    @classmethod
    def _require_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("DualBaselineAssessment identifier fields must not be empty")
        return cleaned


class BaselineFreshnessResult(GovernanceModel):
    """Pre-publish recheck proving selected main and Prod baselines remain current."""

    fresh: bool = Field(strict=True)
    assessment_id: str
    checked_main_revision_ref: str | None = None
    checked_prod_release_id: str | None = None
    checked_prod_revision_ref: str | None = None
    issues: tuple[DualBaselineIssue, ...] = ()


def _evaluate_main_baseline(
    *,
    candidate_contract: OpenDataContractStandard,
    contract_id: str,
    main_contract: OpenDataContractStandard | None,
    main_revision_ref: str | None,
    merge_conflicts: Sequence[MergeConflict],
    upstream_enum_evidence: Mapping[str, AbstractSet[str]] | None,
) -> tuple[BaselineEvaluationRecord | None, list[DualBaselineIssue]]:
    """Evaluate candidate contract against the protected main baseline."""
    cleaned_main_ref = (main_revision_ref or "").strip()
    if main_contract is None or not cleaned_main_ref:
        return (
            None,
            [
                DualBaselineIssue(
                    code=DualBaselineReasonCode.MAIN_BASELINE_MISSING,
                    message=(
                        "Protected main baseline contract and exact main_revision_ref "
                        "are required for dual-baseline governance."
                    ),
                    baseline=BaselineKind.PROTECTED_MAIN,
                )
            ],
        )

    if not isinstance(main_contract, OpenDataContractStandard):
        raise TypeError(
            "main_contract must be OpenDataContractStandard, "
            f"got {type(main_contract).__name__}"
        )

    issues: list[DualBaselineIssue] = []
    main_contract_id = str(main_contract.id or "").strip()
    if main_contract_id != contract_id:
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.BASELINE_CONTRACT_ID_MISMATCH,
                message=(
                    f"Protected main baseline contract ID '{main_contract_id}' "
                    f"does not match candidate contract ID '{contract_id}'."
                ),
                baseline=BaselineKind.PROTECTED_MAIN,
            )
        )

    main_decision = evaluate_governance_decision(
        main_contract,
        candidate_contract,
        merge_conflicts=merge_conflicts,
        upstream_enum_evidence=upstream_enum_evidence,
    )
    main_record = BaselineEvaluationRecord(
        baseline_kind=BaselineKind.PROTECTED_MAIN,
        revision_ref=cleaned_main_ref,
        release_id=None,
        contract_version=str(main_contract.version or "").strip() or None,
        decision=main_decision,
    )
    return main_record, issues


def _evaluate_prod_baseline(
    *,
    candidate_contract: OpenDataContractStandard,
    contract_id: str,
    prior_prod_release: PriorProdReleaseRef | None,
    prod_deployment_evidence: ProdDeploymentEvidence | None,
    initial_release: bool,
    prod_history_verified_empty: bool,
    prod_baseline_error: str | None,
    require_prod_convergence: bool,
    merge_conflicts: Sequence[MergeConflict],
    upstream_enum_evidence: Mapping[str, AbstractSet[str]] | None,
) -> tuple[BaselineEvaluationRecord | None, bool, list[DualBaselineIssue]]:
    """Evaluate candidate contract against the authoritative prior Prod ContractRelease."""
    issues: list[DualBaselineIssue] = []

    if prod_baseline_error and prod_baseline_error.strip():
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.PROD_BASELINE_LOOKUP_FAILED,
                message=(
                    "Failed to resolve authoritative prior Prod release baseline: "
                    f"{prod_baseline_error.strip()}"
                ),
                baseline=BaselineKind.PRIOR_PROD_RELEASE,
            )
        )
        return None, False, issues

    if prior_prod_release is None:
        if not initial_release:
            issues.append(
                DualBaselineIssue(
                    code=DualBaselineReasonCode.PROD_BASELINE_MISSING,
                    message=(
                        "Authoritative prior Prod ContractRelease baseline is missing; "
                        "cannot silently treat as an initial release."
                    ),
                    baseline=BaselineKind.PRIOR_PROD_RELEASE,
                )
            )
            return None, False, issues
        if not prod_history_verified_empty:
            issues.append(
                DualBaselineIssue(
                    code=DualBaselineReasonCode.FIRST_RELEASE_UNCONFIRMED,
                    message=(
                        "Initial release requires confirmed empty Prod release history "
                        "(prod_history_verified_empty=True)."
                    ),
                    baseline=BaselineKind.PRIOR_PROD_RELEASE,
                )
            )
            return None, False, issues
        return None, True, issues

    if initial_release:
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.INITIAL_RELEASE_CONFLICT,
                message=(
                    f"initial_release=True conflicts with existing prior Prod release "
                    f"'{prior_prod_release.contract_release_id}'."
                ),
                baseline=BaselineKind.PRIOR_PROD_RELEASE,
            )
        )

    if prior_prod_release.contract_id != contract_id:
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.BASELINE_CONTRACT_ID_MISMATCH,
                message=(
                    f"Prior Prod release contract ID '{prior_prod_release.contract_id}' "
                    f"does not match candidate contract ID '{contract_id}'."
                ),
                baseline=BaselineKind.PRIOR_PROD_RELEASE,
            )
        )

    prod_contract = prior_prod_release.to_contract()
    prod_decision = evaluate_governance_decision(
        prod_contract,
        candidate_contract,
        merge_conflicts=merge_conflicts,
        upstream_enum_evidence=upstream_enum_evidence,
    )
    prod_record = BaselineEvaluationRecord(
        baseline_kind=BaselineKind.PRIOR_PROD_RELEASE,
        revision_ref=prior_prod_release.source_revision_ref,
        release_id=prior_prod_release.contract_release_id,
        contract_version=prior_prod_release.contract_version,
        decision=prod_decision,
    )

    if require_prod_convergence:
        issues.extend(
            _validate_prod_convergence(
                prior_release_id=prior_prod_release.contract_release_id,
                evidence=prod_deployment_evidence,
            )
        )

    return prod_record, False, issues


def evaluate_dual_baseline(
    *,
    candidate_contract: OpenDataContractStandard,
    candidate_revision_ref: str,
    main_contract: OpenDataContractStandard | None,
    main_revision_ref: str | None,
    prior_prod_release: PriorProdReleaseRef | None = None,
    prod_deployment_evidence: ProdDeploymentEvidence | None = None,
    initial_release: bool = False,
    prod_history_verified_empty: bool = False,
    prod_baseline_error: str | None = None,
    require_prod_convergence: bool = True,
    merge_conflicts: Sequence[MergeConflict] = (),
    upstream_enum_evidence: Mapping[str, AbstractSet[str]] | None = None,
) -> DualBaselineAssessment:
    """Evaluate one candidate contract against protected main and prior Prod release."""
    if not isinstance(candidate_contract, OpenDataContractStandard):
        raise TypeError(
            "candidate_contract must be OpenDataContractStandard, "
            f"got {type(candidate_contract).__name__}"
        )
    if not isinstance(candidate_revision_ref, str) or not candidate_revision_ref.strip():
        raise ValueError("candidate_revision_ref must be a non-empty string")

    cleaned_candidate_ref = candidate_revision_ref.strip()
    contract_id = str(candidate_contract.id or "").strip()
    if not contract_id:
        raise ValueError("candidate_contract.id must not be empty")

    main_record, main_issues = _evaluate_main_baseline(
        candidate_contract=candidate_contract,
        contract_id=contract_id,
        main_contract=main_contract,
        main_revision_ref=main_revision_ref,
        merge_conflicts=merge_conflicts,
        upstream_enum_evidence=upstream_enum_evidence,
    )
    prod_record, is_first_release, prod_issues = _evaluate_prod_baseline(
        candidate_contract=candidate_contract,
        contract_id=contract_id,
        prior_prod_release=prior_prod_release,
        prod_deployment_evidence=prod_deployment_evidence,
        initial_release=initial_release,
        prod_history_verified_empty=prod_history_verified_empty,
        prod_baseline_error=prod_baseline_error,
        require_prod_convergence=require_prod_convergence,
        merge_conflicts=merge_conflicts,
        upstream_enum_evidence=upstream_enum_evidence,
    )

    sorted_issues = tuple(
        sorted(
            [*main_issues, *prod_issues],
            key=lambda item: (
                item.code.value,
                item.baseline.value if item.baseline is not None else "",
                item.message,
            ),
        )
    )
    non_weakening = bool(
        (main_record is not None and main_record.decision.policy.non_weakening_violation)
        or (prod_record is not None and prod_record.decision.policy.non_weakening_violation)
    )
    overall_decision = _aggregate_decision(
        main_record=main_record,
        prod_record=prod_record,
        issues=sorted_issues,
    )
    assessment_id = deterministic_uuid5(
        SEMAPACT_DUAL_BASELINE_NAMESPACE,
        {
            "contract_id": contract_id,
            "candidate_revision_ref": cleaned_candidate_ref,
            "main_revision_ref": main_record.revision_ref if main_record else None,
            "main_decision_id": main_record.decision.decision_id if main_record else None,
            "prod_release_id": prod_record.release_id if prod_record else None,
            "prod_revision_ref": prod_record.revision_ref if prod_record else None,
            "prod_decision_id": prod_record.decision.decision_id if prod_record else None,
            "is_first_release": is_first_release,
            "issues": [(i.code.value, i.baseline.value if i.baseline else None) for i in sorted_issues],
        },
    )

    return DualBaselineAssessment(
        assessment_id=assessment_id,
        contract_id=contract_id,
        candidate_revision_ref=cleaned_candidate_ref,
        main_baseline=main_record,
        prod_baseline=prod_record,
        prod_deployment_evidence=prod_deployment_evidence,
        is_first_release=is_first_release,
        decision=overall_decision,
        non_weakening_violation=non_weakening,
        issues=sorted_issues,
    )


def verify_dual_baseline_freshness(
    assessment: DualBaselineAssessment,
    *,
    current_main_revision_ref: str | None,
    current_prod_release_id: str | None,
    current_prod_revision_ref: str | None = None,
) -> BaselineFreshnessResult:
    """Recheck before publication that assessed main and Prod baselines remain current."""
    if not isinstance(assessment, DualBaselineAssessment):
        raise TypeError(
            "assessment must be DualBaselineAssessment, "
            f"got {type(assessment).__name__}"
        )

    issues: list[DualBaselineIssue] = []
    cleaned_main = (current_main_revision_ref or "").strip() or None
    cleaned_prod_id = (current_prod_release_id or "").strip() or None
    cleaned_prod_rev = (current_prod_revision_ref or "").strip() or None

    if assessment.main_baseline is None or cleaned_main is None:
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.MAIN_BASELINE_MISSING,
                message="Cannot verify baseline freshness without a current protected main revision.",
                baseline=BaselineKind.PROTECTED_MAIN,
            )
        )
    elif cleaned_main != assessment.main_baseline.revision_ref:
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.STALE_MAIN_BASELINE,
                message=(
                    f"Assessed main baseline '{assessment.main_baseline.revision_ref}' is stale; "
                    f"current protected main is '{cleaned_main}'."
                ),
                baseline=BaselineKind.PROTECTED_MAIN,
            )
        )

    if assessment.is_first_release:
        if cleaned_prod_id is not None or cleaned_prod_rev is not None:
            observed_ref = cleaned_prod_id or cleaned_prod_rev
            issues.append(
                DualBaselineIssue(
                    code=DualBaselineReasonCode.STALE_PROD_BASELINE,
                    message=(
                        "Initial-release assessment is stale because a Prod ContractRelease "
                        f"'{observed_ref}' now exists."
                    ),
                    baseline=BaselineKind.PRIOR_PROD_RELEASE,
                )
            )
    else:
        if assessment.prod_baseline is None or cleaned_prod_id is None:
            issues.append(
                DualBaselineIssue(
                    code=DualBaselineReasonCode.PROD_BASELINE_MISSING,
                    message="Cannot verify Prod baseline freshness without current authoritative Prod release ID.",
                    baseline=BaselineKind.PRIOR_PROD_RELEASE,
                )
            )
        elif cleaned_prod_id != assessment.prod_baseline.release_id:
            issues.append(
                DualBaselineIssue(
                    code=DualBaselineReasonCode.STALE_PROD_BASELINE,
                    message=(
                        f"Assessed Prod baseline '{assessment.prod_baseline.release_id}' is stale; "
                        f"current authoritative Prod release is '{cleaned_prod_id}'."
                    ),
                    baseline=BaselineKind.PRIOR_PROD_RELEASE,
                )
            )
        elif (
            cleaned_prod_rev is not None
            and cleaned_prod_rev != assessment.prod_baseline.revision_ref
        ):
            issues.append(
                DualBaselineIssue(
                    code=DualBaselineReasonCode.STALE_PROD_BASELINE,
                    message=(
                        f"Assessed Prod revision '{assessment.prod_baseline.revision_ref}' is stale; "
                        f"current Prod revision is '{cleaned_prod_rev}'."
                    ),
                    baseline=BaselineKind.PRIOR_PROD_RELEASE,
                )
            )

    sorted_issues = tuple(
        sorted(
            issues,
            key=lambda item: (
                item.code.value,
                item.baseline.value if item.baseline is not None else "",
                item.message,
            ),
        )
    )
    return BaselineFreshnessResult(
        fresh=not sorted_issues,
        assessment_id=assessment.assessment_id,
        checked_main_revision_ref=cleaned_main,
        checked_prod_release_id=cleaned_prod_id,
        checked_prod_revision_ref=cleaned_prod_rev,
        issues=sorted_issues,
    )


def _validate_prod_convergence(
    *,
    prior_release_id: str,
    evidence: ProdDeploymentEvidence | None,
) -> list[DualBaselineIssue]:
    if evidence is None:
        return [
            DualBaselineIssue(
                code=DualBaselineReasonCode.PROD_DEPLOYMENT_EVIDENCE_MISSING,
                message=(
                    f"Missing Prod deployment convergence evidence for latest published "
                    f"release '{prior_release_id}'."
                ),
                baseline=BaselineKind.PRIOR_PROD_RELEASE,
            )
        ]

    issues: list[DualBaselineIssue] = []
    if evidence.release_id != prior_release_id:
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.PROD_PUBLICATION_DEPLOYMENT_DIVERGENCE,
                message=(
                    f"Latest published release '{prior_release_id}' diverges from deployed "
                    f"Prod release evidence '{evidence.release_id}'."
                ),
                baseline=BaselineKind.PRIOR_PROD_RELEASE,
            )
        )
    if evidence.deployment_status != "SUCCEEDED":
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.PROD_DEPLOYMENT_FAILED,
                message=(
                    f"Latest published release '{prior_release_id}' failed Prod deployment "
                    f"(status={evidence.deployment_status})."
                ),
                baseline=BaselineKind.PRIOR_PROD_RELEASE,
            )
        )
    if evidence.reconciliation_status is not RuntimeDriftStatus.IN_SYNC:
        recon_label = (
            evidence.reconciliation_status.value
            if evidence.reconciliation_status is not None
            else "UNVERIFIED"
        )
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.PROD_DEPLOYMENT_NOT_CONVERGED,
                message=(
                    f"Latest published release '{prior_release_id}' has not converged in Prod "
                    f"(reconciliation_status={recon_label})."
                ),
                baseline=BaselineKind.PRIOR_PROD_RELEASE,
            )
        )
    if (
        evidence.runtime_release_id is not None
        and evidence.runtime_release_id != prior_release_id
    ):
        issues.append(
            DualBaselineIssue(
                code=DualBaselineReasonCode.PROD_RUNTIME_LEDGER_CONFLICT,
                message=(
                    f"Runtime Prod release '{evidence.runtime_release_id}' conflicts with "
                    f"ledger latest published release '{prior_release_id}'."
                ),
                baseline=BaselineKind.PRIOR_PROD_RELEASE,
            )
        )
    return issues


def _aggregate_decision(
    *,
    main_record: BaselineEvaluationRecord | None,
    prod_record: BaselineEvaluationRecord | None,
    issues: tuple[DualBaselineIssue, ...],
) -> DecisionResult:
    if issues:
        return DecisionResult.BLOCK

    decisions = [
        record.decision.decision
        for record in (main_record, prod_record)
        if record is not None
    ]
    if not decisions or DecisionResult.BLOCK in decisions:
        return DecisionResult.BLOCK
    if DecisionResult.REVIEW in decisions:
        return DecisionResult.REVIEW
    return DecisionResult.ALLOW
