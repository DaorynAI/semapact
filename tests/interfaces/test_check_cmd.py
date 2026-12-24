"""TDD CLI integration tests for unified `semapact check list` and `semapact check run`."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime

from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
)

from semapact.application.services.release_workflow import (
    ReleaseFinalizer,
    ReleaseWorkflowService,
)
from semapact.history.operational_registry import create_operational_check_history_store
from semapact.interfaces.cli import main
from semapact.interfaces.outcomes import CliExitCode
from semapact.utils.yaml_utils import dump_yaml


def _contract(
    *,
    version: str = "1.0.0",
    status: str = "active",
    drop_quality: bool = False,
    include_extra: bool = False,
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
    if include_extra:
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
        id="orders-dp",
        name="Orders",
        version=version,
        status=status,
        schema=[SchemaObject(name="orders", properties=props)],
    )


def _run_cli(monkeypatch, capsys, argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["semapact", *argv])
    code = main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_check_list_outputs_deterministic_builtin_checks(monkeypatch, capsys) -> None:
    code, out, err = _run_cli(monkeypatch, capsys, ["check", "list", "--output", "json"])
    assert code == int(CliExitCode.SUCCESS), err
    payload = json.loads(out)
    ids = [item["check_id"] for item in payload["checks"]]
    assert ids == [
        "governance.approval",
        "governance.dual_baseline",
        "governance.policy",
        "odcs.lint",
        "runtime.readiness",
        "dq.datacontract",
        "runtime.reconcile",
    ]
    assert all(item["trust_source"] == "BUILTIN" for item in payload["checks"])

    # Tier filter
    code_l0, out_l0, _ = _run_cli(
        monkeypatch,
        capsys,
        ["check", "list", "--tier", "L0_STATIC", "--output", "json"],
    )
    assert code_l0 == int(CliExitCode.SUCCESS)
    l0_payload = json.loads(out_l0)
    assert all(item["tier"] == "L0_STATIC" for item in l0_payload["checks"])
    assert len(l0_payload["checks"]) == 4


def test_cli_check_run_standalone_and_operational_history_persistence(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    candidate_path = tmp_path / "candidate.yaml"
    dump_yaml(_contract(), candidate_path)
    db_path = tmp_path / "ops_checks.sqlite"
    uri = f"sqlite:///{db_path}"

    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "odcs.lint",
            "--candidate",
            str(candidate_path),
            "--candidate-revision-ref",
            "git:cand-1",
            "--run-id",
            "run-cli-001",
            "--operational-history",
            uri,
            "--output",
            "json",
        ],
    )
    assert code == int(CliExitCode.SUCCESS), err
    payload = json.loads(out)
    assert payload["overall_outcome"] == "PASS"
    assert len(payload["results"]) == 1
    assert payload["results"][0]["check_id"] == "odcs.lint"
    assert payload["results"][0]["feedback_summary"]["outcome"] == "PASS"
    assert len(payload["persisted_record_ids"]) == 1

    store = create_operational_check_history_store(uri)
    assert store is not None
    records = store.list_check_results(run_id="run-cli-001")
    assert len(records) == 1
    assert records[0].check_result.check_id == "odcs.lint"


def test_cli_check_run_blocks_anti_reward_hacking_and_short_circuits_with_governance_exit_code(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    base_path = tmp_path / "base.yaml"
    tampered_path = tmp_path / "tampered.yaml"
    dump_yaml(_contract(), base_path)
    dump_yaml(_contract(drop_quality=True), tampered_path)

    code, out, _ = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "odcs.lint",
            "--check",
            "governance.policy",
            "--check",
            "dq.datacontract",
            "--base",
            str(base_path),
            "--base-revision-ref",
            "git:main-10",
            "--candidate",
            str(tampered_path),
            "--candidate-revision-ref",
            "git:feat-hack",
            "--output",
            "json",
        ],
    )
    assert code == int(CliExitCode.GOVERNANCE_BLOCKED)
    payload = json.loads(out)
    assert payload["overall_outcome"] == "BLOCK"
    assert payload["short_circuited_at_tier"] == "L0_STATIC"
    by_id = {r["check_id"]: r for r in payload["results"]}
    assert by_id["odcs.lint"]["outcome"] == "PASS"
    assert by_id["governance.policy"]["outcome"] == "BLOCK"
    assert by_id["governance.policy"]["failure_class"] == "NON_WEAKENING_VIOLATION"
    assert by_id["dq.datacontract"]["outcome"] == "SKIPPED"
    assert by_id["dq.datacontract"]["failure_class"] == "SHORT_CIRCUITED"


def test_cli_check_run_dual_baseline_and_approval_end_to_end(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    prev = _contract(version="1.0.0")
    prev.name = "Orders prev"
    workflow = ReleaseWorkflowService()
    v1_bundle = workflow.assess(
        prev,
        _contract(version="1.0.0"),
        base_revision_ref="git:init",
        candidate_revision_ref="git:prod-101",
    )
    prod_release = ReleaseFinalizer().finalize(v1_bundle)

    main_path = tmp_path / "main.yaml"
    cand_path = tmp_path / "cand.yaml"
    prod_release_path = tmp_path / "prod-release.json"
    bundle_path = tmp_path / "release-bundle.json"
    approval_path = tmp_path / "approval.json"

    main_contract = prod_release.to_contract()
    cand_contract = _contract(version=prod_release.contract_version, include_extra=True)
    dump_yaml(main_contract, main_path)
    dump_yaml(cand_contract, cand_path)
    prod_release_path.write_text(prod_release.model_dump_json(), encoding="utf-8")

    next_bundle = workflow.assess(
        main_contract,
        cand_contract,
        base_revision_ref="git:main-200",
        candidate_revision_ref="git:cand-201",
    )
    next_approval = workflow.approve(
        next_bundle,
        actor_reference="github:user:reviewer",
        recorded_at=datetime(2026, 12, 24, 6, 30, tzinfo=UTC),
    )
    bundle_path.write_text(next_bundle.model_dump_json(), encoding="utf-8")
    approval_path.write_text(next_approval.model_dump_json(), encoding="utf-8")

    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "governance.dual_baseline",
            "--check",
            "governance.approval",
            "--candidate",
            str(cand_path),
            "--candidate-revision-ref",
            "git:cand-201",
            "--main-base",
            str(main_path),
            "--main-revision-ref",
            "git:main-200",
            "--prod-release",
            str(prod_release_path),
            "--prod-deployment-status",
            "SUCCEEDED",
            "--prod-reconciliation-status",
            "IN_SYNC",
            "--bundle",
            str(bundle_path),
            "--approval",
            str(approval_path),
            "--output",
            "json",
        ],
    )
    assert code == int(CliExitCode.SUCCESS), err
    payload = json.loads(out)
    assert payload["overall_outcome"] == "PASS"
    by_id = {r["check_id"]: r for r in payload["results"]}
    assert by_id["governance.dual_baseline"]["outcome"] == "PASS"
    assert by_id["governance.dual_baseline"]["evidence"]["prod_release_id"] == prod_release.contract_release_id
    assert by_id["governance.approval"]["outcome"] == "PASS"


def test_cli_check_run_requires_explicit_check_or_all(monkeypatch, capsys) -> None:
    code, _, err = _run_cli(
        monkeypatch,
        capsys,
        ["check", "run", "--candidate-revision-ref", "git:cand-1"],
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)
    assert "check" in err.lower()
