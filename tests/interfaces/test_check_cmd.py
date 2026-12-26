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
        "source.recon",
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


def test_cli_check_run_dual_baseline_selects_highest_semver_release_from_repo(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    """P0 regression: repo ledger lookup must select highest semver release, never UUID lexicographical order."""
    from semapact.platforms.git import GitWorkingTreeHistoryRepository

    workflow = ReleaseWorkflowService()
    repo = GitWorkingTreeHistoryRepository(tmp_path)

    # Create 1.0.1 and 2.0.0 releases; ensure whichever UUID sorts last, 2.0.0 is selected
    base_1 = _contract(version="1.0.0")
    base_1.name = "Orders prev 1"
    rel_1 = ReleaseFinalizer().finalize(
        workflow.assess(
            base_1,
            _contract(version="1.0.0"),
            base_revision_ref="git:b1",
            candidate_revision_ref="git:p1",
        )
    )
    base_2 = _contract(version="1.9.0")
    base_2.name = "Orders prev 2"
    rel_2_bundle = workflow.assess(
        base_2,
        _contract(version="1.9.0", include_extra=True),
        base_revision_ref="git:b2",
        candidate_revision_ref="git:p2",
    )
    rel_2 = ReleaseFinalizer().finalize(
        rel_2_bundle,
        approval=workflow.approve(
            rel_2_bundle,
            actor_reference="github:user:reviewer",
            recorded_at=datetime(2026, 12, 24, 6, 30, tzinfo=UTC),
        ),
    )
    repo.put_contract_release(rel_1)
    repo.put_contract_release(rel_2)

    # Force repository listing to return the older release LAST (simulating UUID sort inversion)
    monkeypatch.setattr(
        GitWorkingTreeHistoryRepository,
        "list_contract_releases",
        lambda self, cid: (rel_2, rel_1),
    )

    assert rel_2.contract_version == "1.10.0"
    assert rel_1.contract_version == "1.0.1"

    main_path = tmp_path / "main.yaml"
    cand_path = tmp_path / "cand.yaml"
    main_contract = rel_2.to_contract()
    cand_contract = rel_2.to_contract()
    dump_yaml(main_contract, main_path)
    dump_yaml(cand_contract, cand_path)

    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "governance.dual_baseline",
            "--candidate",
            str(cand_path),
            "--candidate-revision-ref",
            "git:cand-latest",
            "--main-base",
            str(main_path),
            "--main-revision-ref",
            "git:main-latest",
            "--repository-root",
            str(tmp_path),
            "--prod-deployment-status",
            "SUCCEEDED",
            "--prod-reconciliation-status",
            "IN_SYNC",
            "--output",
            "json",
        ],
    )
    assert code == int(CliExitCode.SUCCESS), err
    payload = json.loads(out)
    res = payload["results"][0]
    assert res["evidence"]["prod_release_id"] == rel_2.contract_release_id


def test_cli_check_run_malformed_yaml_emits_structured_json_short_circuit_and_persists_history(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    """P1: broken candidate YAML with --contract-id must flow through odcs.lint for JSON + history + short-circuit."""
    broken_yaml = tmp_path / "broken.yaml"
    broken_yaml.write_text("apiVersion: [unclosed_yaml\n", encoding="utf-8")
    db_path = tmp_path / "malformed_ops.sqlite"
    uri = f"sqlite:///{db_path}"

    code, out, _ = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "odcs.lint",
            "--check",
            "dq.datacontract",
            "--contract-id",
            "orders-dp",
            "--candidate",
            str(broken_yaml),
            "--candidate-revision-ref",
            "git:agent-broken-yaml",
            "--run-id",
            "run-malformed-01",
            "--operational-history",
            uri,
            "--output",
            "json",
        ],
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)
    payload = json.loads(out)
    assert payload["overall_outcome"] == "FAIL"
    assert payload["short_circuited_at_tier"] == "L0_STATIC"
    by_id = {r["check_id"]: r for r in payload["results"]}
    assert by_id["odcs.lint"]["outcome"] == "FAIL"
    assert by_id["odcs.lint"]["failure_class"] == "SCHEMA_SYNTAX"
    assert by_id["odcs.lint"]["feedback_summary"]["pointers"]
    assert by_id["dq.datacontract"]["outcome"] == "SKIPPED"
    assert by_id["dq.datacontract"]["failure_class"] == "SHORT_CIRCUITED"

    store = create_operational_check_history_store(uri)
    assert store is not None
    records = store.list_check_results(run_id="run-malformed-01")
    assert len(records) == 2
    assert {r.check_result.check_id for r in records} == {"odcs.lint", "dq.datacontract"}


def test_cli_check_run_source_recon_duckdb_e2e_and_operational_history(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    import duckdb
    import yaml

    from semapact.verification import (
        ComparisonMode,
        ControlTotalExpectation,
        ControlTotalMetricType,
        ControlTotalsContract,
        ControlTotalSnapshot,
    )

    db_file = tmp_path / "recon.duckdb"
    con = duckdb.connect(str(db_file))
    try:
        con.execute("CREATE TABLE dp_orders (order_id VARCHAR, amount DOUBLE)")
        con.execute("INSERT INTO dp_orders VALUES ('o1', 100.0), ('o2', 200.0)")
    finally:
        con.close()

    ct = ControlTotalsContract(
        contract_id="orders-dp",
        target_asset="dp_orders",
        data_slice="2026-12-25",
        expectations=(
            ControlTotalExpectation(
                expectation_id="row_count",
                metric_type=ControlTotalMetricType.ROW_COUNT,
                comparison=ComparisonMode.EXACT,
            ),
            ControlTotalExpectation(
                expectation_id="sum_amount",
                metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                column="amount",
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=1e-4,
            ),
        ),
    )
    ct_path = tmp_path / "control_totals.yaml"
    ct_path.write_text(
        yaml.safe_dump(ct.model_dump(mode="json"), sort_keys=True),
        encoding="utf-8",
    )

    good_snap = ControlTotalSnapshot(
        contract_id="orders-dp",
        data_slice="2026-12-25",
        captured_at=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
        totals={"row_count": 2.0, "sum_amount": 300.0},
    ).with_computed_digest()
    good_snap_path = tmp_path / "snap_good.json"
    good_snap_path.write_text(good_snap.model_dump_json(), encoding="utf-8")

    ops_uri = f"sqlite:///{tmp_path / 'recon_ops.sqlite'}"
    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "source.recon",
            "--control-totals",
            str(ct_path),
            "--control-totals-snapshot",
            str(good_snap_path),
            "--duckdb-path",
            str(db_file),
            "--candidate-revision-ref",
            "git:cand-recon-1",
            "--data-slice",
            "2026-12-25",
            "--run-id",
            "run-recon-001",
            "--operational-history",
            ops_uri,
            "--output",
            "json",
        ],
    )
    assert code == int(CliExitCode.SUCCESS), err
    payload = json.loads(out)
    assert payload["overall_outcome"] == "PASS"
    assert payload["results"][0]["check_id"] == "source.recon"
    assert len(payload["persisted_record_ids"]) == 1

    store = create_operational_check_history_store(ops_uri)
    assert store is not None
    records = store.list_check_results(run_id="run-recon-001")
    assert len(records) == 1
    assert records[0].check_result.check_id == "source.recon"

    # Mandatory with no driver/path -> BLOCK + UNSUPPORTED_MANDATORY_CHECK (exit code GOVERNANCE_BLOCKED)
    code_block, out_block, _ = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "source.recon",
            "--control-totals",
            str(ct_path),
            "--control-totals-snapshot",
            str(good_snap_path),
            "--source-recon-mandatory",
            "--candidate-revision-ref",
            "git:cand-recon-2",
            "--data-slice",
            "2026-12-25",
            "--output",
            "json",
        ],
    )
    assert code_block == int(CliExitCode.GOVERNANCE_BLOCKED)
    block_payload = json.loads(out_block)
    assert block_payload["overall_outcome"] == "BLOCK"
    assert block_payload["results"][0]["failure_class"] == "UNSUPPORTED_MANDATORY_CHECK"

    # Mismatched snapshot -> FAIL + CONTROL_TOTALS_MISMATCH (exit code VALIDATION_FAILED)
    bad_snap = ControlTotalSnapshot(
        contract_id="orders-dp",
        data_slice="2026-12-25",
        captured_at=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
        totals={"row_count": 99.0, "sum_amount": 300.0},
    ).with_computed_digest()
    bad_snap_path = tmp_path / "snap_bad.json"
    bad_snap_path.write_text(bad_snap.model_dump_json(), encoding="utf-8")

    code_fail, out_fail, _ = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "source.recon",
            "--control-totals",
            str(ct_path),
            "--control-totals-snapshot",
            str(bad_snap_path),
            "--duckdb-path",
            str(db_file),
            "--candidate-revision-ref",
            "git:cand-recon-3",
            "--data-slice",
            "2026-12-25",
            "--output",
            "json",
        ],
    )
    assert code_fail == int(CliExitCode.VALIDATION_FAILED)
    fail_payload = json.loads(out_fail)
    assert fail_payload["overall_outcome"] == "FAIL"
    assert fail_payload["results"][0]["failure_class"] == "CONTROL_TOTALS_MISMATCH"
    assert fail_payload["results"][0]["feedback_summary"]["pointers"]


def test_cli_check_run_source_recon_defers_tampered_snapshot_and_malformed_contract_to_structured_block(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    """P1 regression: tampered snapshot or malformed control-totals emits structured BLOCK JSON, short-circuits L2, and persists history."""
    import duckdb
    import yaml

    from semapact.verification import (
        ComparisonMode,
        ControlTotalExpectation,
        ControlTotalMetricType,
        ControlTotalsContract,
        ControlTotalSnapshot,
    )

    db_file = tmp_path / "recon_defer.duckdb"
    con = duckdb.connect(str(db_file))
    try:
        con.execute("CREATE TABLE dp_orders (order_id VARCHAR, amount DOUBLE)")
        con.execute("INSERT INTO dp_orders VALUES ('o1', 100.0)")
    finally:
        con.close()

    ct = ControlTotalsContract(
        contract_id="orders-dp",
        target_asset="dp_orders",
        data_slice="2026-12-25",
        expectations=(
            ControlTotalExpectation(
                expectation_id="row_count",
                metric_type=ControlTotalMetricType.ROW_COUNT,
                comparison=ComparisonMode.EXACT,
            ),
        ),
    )
    ct_path = tmp_path / "ct.yaml"
    ct_path.write_text(
        yaml.safe_dump(ct.model_dump(mode="json"), sort_keys=True),
        encoding="utf-8",
    )

    # 1. Tampered snapshot digest -> structured BLOCK JSON + L2 short-circuit + SQLite history
    tampered_snap = ControlTotalSnapshot(
        contract_id="orders-dp",
        data_slice="2026-12-25",
        captured_at=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
        totals={"row_count": 1.0},
    ).with_computed_digest()
    raw_snap_dict = tampered_snap.model_dump(mode="json")
    raw_snap_dict["totals"]["row_count"] = 999.0  # tamper after digest
    tampered_snap_path = tmp_path / "tampered_snap.json"
    tampered_snap_path.write_text(json.dumps(raw_snap_dict), encoding="utf-8")

    ops_uri = f"sqlite:///{tmp_path / 'tampered_ops.sqlite'}"
    code, out, _ = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "source.recon",
            "--check",
            "dq.datacontract",
            "--control-totals",
            str(ct_path),
            "--control-totals-snapshot",
            str(tampered_snap_path),
            "--duckdb-path",
            str(db_file),
            "--candidate-revision-ref",
            "git:cand-tampered",
            "--data-slice",
            "2026-12-25",
            "--run-id",
            "run-tampered-snap",
            "--operational-history",
            ops_uri,
            "--output",
            "json",
        ],
    )
    assert code == int(CliExitCode.GOVERNANCE_BLOCKED)
    payload = json.loads(out)
    assert payload["overall_outcome"] == "BLOCK"
    assert payload["short_circuited_at_tier"] == "L1_LOCAL_EXEC"
    by_id = {r["check_id"]: r for r in payload["results"]}
    assert by_id["source.recon"]["outcome"] == "BLOCK"
    assert any(
        p["rule_id"] == "CONTROL_TOTALS_SNAPSHOT_LOAD_FAILED"
        for p in by_id["source.recon"]["feedback_summary"]["pointers"]
    )
    assert by_id["dq.datacontract"]["outcome"] == "SKIPPED"
    assert by_id["dq.datacontract"]["failure_class"] == "SHORT_CIRCUITED"

    store = create_operational_check_history_store(ops_uri)
    assert store is not None
    records = store.list_check_results(run_id="run-tampered-snap")
    assert len(records) == 2

    # 2. Malformed control-totals file with explicit --contract-id -> structured BLOCK JSON
    broken_ct = tmp_path / "broken_ct.yaml"
    broken_ct.write_text("contract_id: [unclosed\n", encoding="utf-8")
    code_ct, out_ct, _ = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "source.recon",
            "--contract-id",
            "orders-dp",
            "--control-totals",
            str(broken_ct),
            "--duckdb-path",
            str(db_file),
            "--candidate-revision-ref",
            "git:cand-broken-ct",
            "--output",
            "json",
        ],
    )
    assert code_ct == int(CliExitCode.GOVERNANCE_BLOCKED)
    ct_payload = json.loads(out_ct)
    assert ct_payload["overall_outcome"] == "BLOCK"
    assert any(
        p["rule_id"] == "CONTROL_TOTALS_LOAD_FAILED"
        for p in ct_payload["results"][0]["feedback_summary"]["pointers"]
    )

    # 3. Dual driver mutual exclusion (--duckdb-path + --platform databricks --warehouse-id) fails closed
    code_dual, _, err_dual = _run_cli(
        monkeypatch,
        capsys,
        [
            "check",
            "run",
            "--check",
            "source.recon",
            "--control-totals",
            str(ct_path),
            "--duckdb-path",
            str(db_file),
            "--platform",
            "databricks",
            "--warehouse-id",
            "wh-123",
            "--candidate-revision-ref",
            "git:cand-dual",
            "--output",
            "json",
        ],
    )
    assert code_dual == int(CliExitCode.VALIDATION_FAILED)
    assert "mutually exclusive" in err_dual.lower() or "duckdb" in err_dual.lower()
