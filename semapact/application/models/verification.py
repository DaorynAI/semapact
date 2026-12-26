"""Application result and input models for independent verification check runs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from open_data_contract_standard.model import OpenDataContractStandard

from semapact.application.models.release import ReleaseBundle
from semapact.approval import ApprovalRecord
from semapact.governance import PriorProdReleaseRef, ProdDeploymentEvidence
from semapact.history import ApprovalHistoryRepository
from semapact.reconciliation import SystemColumnExclusionPolicy
from semapact.verification import (
    CheckExecutionBatch,
    ControlTotalsContract,
    ControlTotalsMetricReader,
    ControlTotalSnapshot,
    DataContractDQConfig,
)

if TYPE_CHECKING:
    from semapact.application.services.readiness import ReadinessService
    from semapact.application.services.reconciliation import ReconciliationService


@dataclass(frozen=True)
class BuiltinCheckInputs:
    """Immutable, explicit input envelope consumed by built-in independent checks."""

    candidate_contract: OpenDataContractStandard | None = None
    candidate_contract_path: str | None = None
    base_contract: OpenDataContractStandard | None = None
    base_contract_path: str | None = None
    upstream_enum_evidence: Mapping[str, AbstractSet[str]] | None = None
    strict_block_on_review: bool = False

    # Dual-baseline governance inputs
    main_contract: OpenDataContractStandard | None = None
    main_revision_ref: str | None = None
    prior_prod_release: PriorProdReleaseRef | None = None
    prod_deployment_evidence: ProdDeploymentEvidence | None = None
    initial_release: bool = False
    prod_history_verified_empty: bool = False
    prod_baseline_error: str | None = None
    require_prod_convergence: bool = True
    freshness_main_revision_ref: str | None = None
    freshness_prod_release_id: str | None = None
    freshness_prod_revision_ref: str | None = None

    # Approval check inputs
    release_bundle: ReleaseBundle | None = None
    approval_record: ApprovalRecord | None = None
    approval_repository: ApprovalHistoryRepository | None = None

    # Readiness check inputs
    readiness_service: ReadinessService | None = None
    readiness_platform: str | None = None
    readiness_runtime_target: str | None = None

    # Reconciliation check inputs
    reconciliation_service: ReconciliationService | None = None
    reconcile_server_name: str | None = None
    reconcile_fallback_platform: str | None = None
    reconcile_fallback_runtime_target: str | None = None
    system_column_exclusions: SystemColumnExclusionPolicy | None = None

    # Delegated datacontract-cli DQ inputs
    dq_config: DataContractDQConfig | None = None
    dq_version_getter: Callable[[], str] | None = None
    dq_datacontract_cls: type[Any] | None = None

    # Read-only Public Control-Totals source-recon inputs
    control_totals_contract: ControlTotalsContract | None = None
    control_totals_contract_path: str | None = None
    control_totals_snapshot: ControlTotalSnapshot | None = None
    control_totals_snapshot_path: str | None = None
    control_totals_reader: ControlTotalsMetricReader | None = None
    source_recon_mandatory: bool = False


@dataclass(frozen=True)
class VerificationReport:
    """One completed tiered verification run plus optional operational persistence IDs."""

    batch: CheckExecutionBatch
    persisted_record_ids: tuple[str, ...] | None = None
