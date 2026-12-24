"""TDD tests for explicit initial-release draft -> active governed lifecycle transition."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from open_data_contract_standard.model import (
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
)

from semapact.application.services.release_workflow import (
    ReleaseFinalizer,
    ReleaseWorkflowService,
)
from semapact.exceptions import ReleaseValidationError
from semapact.governance import DecisionResult
from semapact.interfaces.commands.release_cmd import run_release_assess
from semapact.lifecycle.changes import (
    ODCS_ROOT_IGNORED_FIELDS,
    ODCS_ROOT_SPECIAL_FIELDS,
    analyze_governance_changes,
)
from semapact.lifecycle.status import (
    LifecycleStatus,
    prepare_contract_for_formal_release,
)
from semapact.utils.yaml_utils import dump_yaml


def _contract(
    *,
    version: str = "0.1.0",
    status: str | None = "draft",
    include_extra: bool = False,
) -> OpenDataContractStandard:
    props = [
        SchemaProperty(
            name="id",
            logicalType="string",
            physicalType="varchar(64)",
            required=True,
            primaryKey=True,
        )
    ]
    if include_extra:
        props.append(
            SchemaProperty(
                name="updated_at",
                logicalType="timestamp",
                physicalType="timestamp",
                required=False,
            )
        )
    return OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders-dp",
        name="Orders",
        version=version,
        status=status,
        schema=[SchemaObject(name="orders", properties=props)],
    )


def test_prepare_contract_for_formal_release_enforces_explicit_draft_activation() -> None:
    draft = _contract(status="draft")
    draft_snapshot = copy.deepcopy(draft)

    # Unactivated draft must fail closed
    with pytest.raises(ReleaseValidationError, match="activate_for_initial_release"):
        prepare_contract_for_formal_release(draft, activate_for_initial_release=False)

    # Explicit activation returns deep-copied active contract without mutating input
    activated = prepare_contract_for_formal_release(
        draft,
        activate_for_initial_release=True,
    )
    assert draft == draft_snapshot
    assert draft.status == "draft"
    assert activated.status == LifecycleStatus.ACTIVE.value

    # Active contract with activate_for_initial_release=True fails closed
    active = _contract(status="active")
    with pytest.raises(ReleaseValidationError, match="already"):
        prepare_contract_for_formal_release(active, activate_for_initial_release=True)

    # Invalid or missing status fails closed
    for bad_status in (None, "", "staging"):
        bad = _contract(status=bad_status)
        with pytest.raises(ReleaseValidationError):
            prepare_contract_for_formal_release(bad, activate_for_initial_release=False)
        with pytest.raises(ReleaseValidationError):
            prepare_contract_for_formal_release(bad, activate_for_initial_release=True)


def test_initial_release_binds_draft_to_active_before_snapshot_digest_and_approval() -> None:
    base_draft = _contract(version="0.1.0", status="draft")
    candidate_draft = _contract(version="0.1.0", status="draft")
    workflow = ReleaseWorkflowService()

    # Without explicit activation flag, formal release assess MUST fail closed
    with pytest.raises(ReleaseValidationError, match="draft"):
        workflow.assess(
            base_draft,
            candidate_draft,
            base_revision_ref="git:main-0",
            candidate_revision_ref="git:cand-1",
        )

    # With explicit activation, status transitions draft -> active BEFORE snapshot/digest
    bundle = workflow.assess(
        base_draft,
        candidate_draft,
        base_revision_ref="git:main-0",
        candidate_revision_ref="git:cand-1",
        activate_for_initial_release=True,
    )

    # Input candidate is never mutated
    assert candidate_draft.status == "draft"

    # Status change is governed and bound into ChangeSet, ReleaseSnapshot, and bundle_digest
    assert any(
        c.path == "status" and c.before == "draft" and c.after == "active"
        for c in bundle.change_set.changes
    )
    snapshot_contract = bundle.release_snapshot.to_contract()
    assert snapshot_contract.status == "active"
    assert snapshot_contract.version == bundle.version_resolution.selected_version

    # Finalizer preserves exact immutable snapshot status without mutating it
    approval = None
    if bundle.decision.decision is DecisionResult.REVIEW:
        approval = workflow.approve(
            bundle,
            actor_reference="github:user:reviewer",
            recorded_at=datetime(2026, 12, 24, 6, 0, tzinfo=UTC),
        )
    release = ReleaseFinalizer().finalize(bundle, approval=approval)
    assert release.released_contract_json == bundle.release_snapshot.released_contract_json
    assert release.to_contract().status == "active"


def test_subsequent_releases_active_to_active_and_active_to_deprecated_remain_stable() -> None:
    workflow = ReleaseWorkflowService()

    # active -> active
    active_bundle = workflow.assess(
        _contract(version="1.0.0", status="active"),
        _contract(version="1.0.0", status="active", include_extra=True),
        base_revision_ref="git:v1",
        candidate_revision_ref="git:v1-1",
    )
    assert active_bundle.release_snapshot.to_contract().status == "active"
    assert active_bundle.version_resolution.selected_version == "1.1.0"

    # active -> deprecated
    dep_bundle = workflow.assess(
        _contract(version="1.1.0", status="active"),
        _contract(version="1.1.0", status="deprecated"),
        base_revision_ref="git:v1-1",
        candidate_revision_ref="git:v1-1-dep",
    )
    assert dep_bundle.release_snapshot.to_contract().status == "deprecated"
    assert any(
        c.path == "status" and c.before == "active" and c.after == "deprecated"
        for c in dep_bundle.change_set.changes
    )


def test_status_is_always_governed_and_never_ignored() -> None:
    assert "status" in ODCS_ROOT_SPECIAL_FIELDS
    assert "status" not in ODCS_ROOT_IGNORED_FIELDS

    changes = analyze_governance_changes(
        _contract(version="1.0.0", status="draft"),
        _contract(version="1.0.0", status="active"),
    )
    assert any(c.field == "status" and c.path == "status" for c in changes)


def test_cli_release_assess_supports_activate_for_initial_release_flag(tmp_path) -> None:
    base = tmp_path / "base.yaml"
    cand = tmp_path / "cand.yaml"
    bundle_out = tmp_path / "bundle.json"
    dump_yaml(_contract(version="0.1.0", status="draft"), base)
    dump_yaml(_contract(version="0.1.0", status="draft"), cand)

    with pytest.raises(ReleaseValidationError):
        run_release_assess(
            SimpleNamespace(
                base=str(base),
                candidate=str(cand),
                base_revision_ref="git:main-0",
                candidate_revision_ref="git:cand-1",
                authority_reference=None,
                runtime_context="auto",
                bundle_out=str(bundle_out),
                activate_for_initial_release=False,
            )
        )

    payload = run_release_assess(
        SimpleNamespace(
            base=str(base),
            candidate=str(cand),
            base_revision_ref="git:main-0",
            candidate_revision_ref="git:cand-1",
            authority_reference=None,
            runtime_context="auto",
            bundle_out=str(bundle_out),
            activate_for_initial_release=True,
        )
    )
    assert '"status":"active"' in payload["release_snapshot"]["released_contract_json"]
