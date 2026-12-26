"""TDD domain tests for Public Control-Totals Contract schema and pure source-recon engine."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from semapact.exceptions import ValidationError
from semapact.verification import (
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    CheckTier,
    ComparisonMode,
    ConservationTerm,
    ControlTotalExpectation,
    ControlTotalMetricType,
    ControlTotalsContract,
    ControlTotalSnapshot,
    MetricObservation,
    ReferenceSourceSpec,
    UnsupportedMetricError,
    assert_readonly_select_sql,
    build_check_result,
    evaluate_control_totals,
    load_control_totals_contract,
    load_control_totals_snapshot,
)
from semapact.verification.redaction import (
    contains_forbidden_sample_keys,
    contains_unredacted_secrets,
)


def _binding(*, contract_id: str = "aemo-dp", data_slice: str | None = "2024-08-01..2024-08-07") -> CheckInputBinding:
    return CheckInputBinding(
        contract_id=contract_id,
        candidate_revision_ref="git:cand-1",
        base_revision_ref="git:main-1",
        environment="dev",
        data_slice=data_slice,
    )


def _sample_contract(
    *,
    contract_id: str = "aemo-dp",
    data_slice: str = "2024-08-01..2024-08-07",
    expectations: tuple[ControlTotalExpectation, ...] | None = None,
) -> ControlTotalsContract:
    return ControlTotalsContract(
        contract_id=contract_id,
        target_asset="dp_unit_dispatch_5m",
        data_slice=data_slice,
        slice_predicate="interval_ts >= '2024-08-01' AND interval_ts < '2024-08-08'",
        expectations=expectations
        or (
            ControlTotalExpectation(
                expectation_id="row_count_total",
                metric_type=ControlTotalMetricType.ROW_COUNT,
                comparison=ComparisonMode.EXACT,
            ),
            ControlTotalExpectation(
                expectation_id="sum_generated_mw",
                metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                column="generated_mw",
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=1e-3,
            ),
        ),
    )


class _StubMetricReader:
    def __init__(
        self,
        *,
        target_values: dict[str, float | None],
        reference_values: dict[str, float | None] | None = None,
        supported_metrics: frozenset[ControlTotalMetricType] | None = None,
        driver_name: str = "stub-readonly",
        raise_on_id: dict[str, Exception] | None = None,
    ) -> None:
        self.driver_name = driver_name
        self.supported_metrics = (
            supported_metrics
            if supported_metrics is not None
            else frozenset(ControlTotalMetricType)
        )
        self._target_values = dict(target_values)
        self._reference_values = dict(reference_values or {})
        self._raise_on_id = dict(raise_on_id or {})

    def read_target_metric(
        self,
        contract: ControlTotalsContract,
        expectation: ControlTotalExpectation,
    ) -> MetricObservation:
        if expectation.expectation_id in self._raise_on_id:
            raise self._raise_on_id[expectation.expectation_id]
        return MetricObservation(
            value=self._target_values[expectation.expectation_id],
            observation_fingerprint="sha256:" + "a" * 64,
            driver_name=self.driver_name,
            metadata={"asset": expectation.target_asset or contract.target_asset},
        )

    def read_reference_metric(
        self,
        contract: ControlTotalsContract,
        expectation: ControlTotalExpectation,
    ) -> MetricObservation:
        return MetricObservation(
            value=self._reference_values[expectation.expectation_id],
            observation_fingerprint="sha256:" + "b" * 64,
            driver_name=self.driver_name,
            metadata={
                "asset": expectation.reference_source.asset
                if expectation.reference_source
                else "ref"
            },
        )


def test_control_totals_contract_loads_deterministically_from_yaml_and_json(tmp_path: Path) -> None:
    contract = _sample_contract()
    yaml_path = tmp_path / "control_totals.yaml"
    json_path = tmp_path / "control_totals.json"

    import yaml

    yaml_path.write_text(
        yaml.safe_dump(contract.model_dump(mode="json"), sort_keys=True),
        encoding="utf-8",
    )
    json_path.write_text(contract.model_dump_json(), encoding="utf-8")

    from_yaml = load_control_totals_contract(yaml_path)
    from_json = load_control_totals_contract(json_path)

    assert from_yaml == contract
    assert from_json == contract
    assert from_yaml.contract_digest() == from_json.contract_digest()
    assert from_yaml.contract_digest().startswith("sha256:")


def test_control_totals_schema_rejects_malformed_and_invalid_inputs() -> None:
    # Missing / blank data_slice
    with pytest.raises(PydanticValidationError):
        _sample_contract(data_slice="   ")

    # Empty expectations
    with pytest.raises(PydanticValidationError):
        ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="dp_unit_dispatch_5m",
            data_slice="2024-08",
            expectations=(),
        )

    # Unknown metric type
    with pytest.raises(PydanticValidationError):
        ControlTotalExpectation.model_validate(
            {
                "expectation_id": "bad_metric",
                "metric_type": "ARBITRARY_SQL",
                "comparison": "EXACT",
            }
        )

    # Duplicate expectation IDs
    dup = ControlTotalExpectation(
        expectation_id="same_id",
        metric_type=ControlTotalMetricType.ROW_COUNT,
        comparison=ComparisonMode.EXACT,
    )
    with pytest.raises(PydanticValidationError):
        _sample_contract(expectations=(dup, dup))

    # Negative, NaN, Inf tolerances
    for bad_tol in (-0.01, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(PydanticValidationError):
            ControlTotalExpectation(
                expectation_id="bad_abs_tol",
                metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                column="generated_mw",
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=bad_tol,
            )
        with pytest.raises(PydanticValidationError):
            ControlTotalExpectation(
                expectation_id="bad_rel_tol",
                metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                column="generated_mw",
                comparison=ComparisonMode.REL_TOL,
                rel_tol=bad_tol,
            )

    # Missing abs_tol for ABS_TOL or rel_tol for REL_TOL
    with pytest.raises(PydanticValidationError):
        ControlTotalExpectation(
            expectation_id="missing_abs_tol",
            metric_type=ControlTotalMetricType.SUM_AGGREGATE,
            column="generated_mw",
            comparison=ComparisonMode.ABS_TOL,
        )
    with pytest.raises(PydanticValidationError):
        ControlTotalExpectation(
            expectation_id="missing_rel_tol",
            metric_type=ControlTotalMetricType.SUM_AGGREGATE,
            column="generated_mw",
            comparison=ComparisonMode.REL_TOL,
        )

    # Non-finite expected_value
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(PydanticValidationError):
            ControlTotalExpectation(
                expectation_id="bad_expected",
                metric_type=ControlTotalMetricType.ROW_COUNT,
                comparison=ComparisonMode.EXACT,
                expected_value=bad_val,
            )

    # Mutually exclusive inline expected_value and reference_source
    with pytest.raises(PydanticValidationError):
        ControlTotalExpectation(
            expectation_id="conflict_baseline",
            metric_type=ControlTotalMetricType.ROW_COUNT,
            comparison=ComparisonMode.EXACT,
            expected_value=10.0,
            reference_source=ReferenceSourceSpec(asset="bronze_dispatch"),
        )

    # ORPHAN_KEY_COUNT mismatched key arity
    with pytest.raises(PydanticValidationError):
        ControlTotalExpectation(
            expectation_id="bad_orphan_arity",
            metric_type=ControlTotalMetricType.ORPHAN_KEY_COUNT,
            key_columns=("duid", "region_id"),
            reference_asset="dp_facilities",
            reference_key_columns=("duid",),
            comparison=ComparisonMode.MAX_THRESHOLD,
            expected_value=0.0,
        )

    # CONSERVATION_SUM zero or non-finite coefficient
    with pytest.raises(PydanticValidationError):
        ConservationTerm(column="discharge_mw", coefficient=0.0)
    with pytest.raises(PydanticValidationError):
        ConservationTerm(column="discharge_mw", coefficient=float("nan"))

    # Extraneous / illegal metric-field combinations fail fast at schema validation time
    with pytest.raises(PydanticValidationError):
        ControlTotalExpectation(
            expectation_id="orphan_with_ref_source",
            metric_type=ControlTotalMetricType.ORPHAN_KEY_COUNT,
            key_columns=("duid",),
            reference_asset="dp_facilities",
            comparison=ComparisonMode.MAX_THRESHOLD,
            reference_source=ReferenceSourceSpec(asset="bronze_dispatchload"),
        )
    with pytest.raises(PydanticValidationError):
        ControlTotalExpectation(
            expectation_id="ref_sum_missing_column",
            metric_type=ControlTotalMetricType.ROW_COUNT,
            comparison=ComparisonMode.EXACT,
            reference_source=ReferenceSourceSpec(
                asset="bronze_dispatchload",
                metric_type=ControlTotalMetricType.SUM_AGGREGATE,
            ),
        )
    with pytest.raises(PydanticValidationError):
        ControlTotalExpectation(
            expectation_id="sum_with_extraneous_keys",
            metric_type=ControlTotalMetricType.SUM_AGGREGATE,
            column="generated_mw",
            key_columns=("duid",),
            comparison=ComparisonMode.EXACT,
        )


def test_control_totals_allows_quoted_business_column_names_load_export_import() -> None:
    from semapact.verification import build_control_total_select_sql

    contract = ControlTotalsContract(
        contract_id="energy-trade",
        target_asset="regional_flows",
        data_slice="2024-08-04",
        expectations=(
            ControlTotalExpectation(
                expectation_id="net_load_export_import",
                metric_type=ControlTotalMetricType.CONSERVATION_SUM,
                terms=(
                    ConservationTerm(column="load", coefficient=1.0),
                    ConservationTerm(column="export", coefficient=-1.0),
                    ConservationTerm(column="import", coefficient=1.0),
                ),
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=1e-4,
                expected_value=0.0,
            ),
        ),
    )
    duckdb_sql = build_control_total_select_sql(contract, contract.expectations[0], quote_char='"')
    dbx_sql = build_control_total_select_sql(contract, contract.expectations[0], quote_char="`")
    assert '"load"' in duckdb_sql and '"export"' in duckdb_sql and '"import"' in duckdb_sql
    assert "`load`" in dbx_sql and "`export`" in dbx_sql and "`import`" in dbx_sql


@pytest.mark.parametrize(
    "malicious_ident",
    [
        "orders; DROP TABLE users",
        "orders -- comment",
        "orders /* block */",
        "a.b.c.d",
        "orders UNION SELECT 1",
        "DROP",
        "INSERT",
        "DELETE",
        "PRAGMA",
    ],
)
def test_control_totals_schema_rejects_sql_injection_in_identifiers(malicious_ident: str) -> None:
    with pytest.raises(PydanticValidationError):
        ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset=malicious_ident,
            data_slice="2024-08",
            expectations=(
                ControlTotalExpectation(
                    expectation_id="cnt",
                    metric_type=ControlTotalMetricType.ROW_COUNT,
                    comparison=ComparisonMode.EXACT,
                ),
            ),
        )


@pytest.mark.parametrize(
    "malicious_predicate",
    [
        "1=1; DROP TABLE dp_unit_dispatch_5m",
        "interval_ts > '2024-08-01' -- bypass",
        "interval_ts > '2024-08-01' /* comment */",
        "EXISTS (DELETE FROM dp_unit_dispatch_5m)",
        "1=1 COPY (SELECT * FROM secret) TO '/tmp/leak.csv'",
        "1=1 ATTACH '/tmp/evil.db' AS evil",
        "1=1 PRAGMA database_list",
        "1=1 ALTER TABLE x ADD COLUMN y INT",
        "1=1 UPDATE x SET a = 1",
        "1=1 INSERT INTO x VALUES (1)",
        "1=1 CREATE TABLE evil(a INT)",
    ],
)
def test_control_totals_schema_rejects_sql_injection_in_slice_predicate(
    malicious_predicate: str,
) -> None:
    with pytest.raises(PydanticValidationError):
        ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="dp_unit_dispatch_5m",
            data_slice="2024-08",
            slice_predicate=malicious_predicate,
            expectations=(
                ControlTotalExpectation(
                    expectation_id="cnt",
                    metric_type=ControlTotalMetricType.ROW_COUNT,
                    comparison=ComparisonMode.EXACT,
                ),
            ),
        )


def test_assert_readonly_select_sql_enforces_single_readonly_select() -> None:
    valid_sql = assert_readonly_select_sql("  SELECT COUNT(*) FROM main.sales.orders WHERE region = 'NSW1'  ")
    assert valid_sql.startswith("SELECT")

    valid_cte = assert_readonly_select_sql("WITH base AS (SELECT duid FROM dp_facilities) SELECT COUNT(*) FROM base")
    assert valid_cte.startswith("WITH")

    for bad_sql in (
        "",
        "DROP TABLE orders",
        "INSERT INTO orders VALUES (1)",
        "UPDATE orders SET amount = 0",
        "DELETE FROM orders",
        "ALTER TABLE orders ADD COLUMN x INT",
        "CREATE TABLE evil AS SELECT 1",
        "COPY orders TO '/tmp/out.parquet'",
        "ATTACH 'evil.duckdb' AS e",
        "PRAGMA version",
        "SELECT 1; DROP TABLE orders",
        "SELECT 1 -- trailing comment",
        "SELECT /* inline comment */ 1",
    ):
        with pytest.raises(ValidationError):
            assert_readonly_select_sql(bad_sql)


def test_control_total_snapshot_digest_verification_and_loader(tmp_path: Path) -> None:
    snap = ControlTotalSnapshot(
        contract_id="aemo-dp",
        data_slice="2024-08-01..2024-08-07",
        captured_at=datetime(2024, 8, 8, 0, 0, tzinfo=UTC),
        totals={"row_count_total": 100.0, "sum_generated_mw": 5000.0},
    ).with_computed_digest()

    snap_path = tmp_path / "snapshot.json"
    snap_path.write_text(snap.model_dump_json(), encoding="utf-8")
    loaded = load_control_totals_snapshot(snap_path)
    assert loaded == snap
    assert loaded.snapshot_digest == snap.compute_snapshot_digest()

    # Tampered digest fails closed at validation time
    with pytest.raises(PydanticValidationError):
        ControlTotalSnapshot(
            contract_id="aemo-dp",
            data_slice="2024-08-01..2024-08-07",
            captured_at=datetime(2024, 8, 8, 0, 0, tzinfo=UTC),
            totals={"row_count_total": 999.0},
            snapshot_digest=snap.snapshot_digest,
        )

    # Stripping snapshot_digest from disk snapshot fails closed on load (anti-tamper bypass)
    stripped = snap.model_dump(mode="json")
    stripped.pop("snapshot_digest", None)
    stripped_path = tmp_path / "stripped_snapshot.json"
    stripped_path.write_text(json.dumps(stripped), encoding="utf-8")
    with pytest.raises(ValidationError, match="snapshot_digest"):
        load_control_totals_snapshot(stripped_path)

    # Passing an unsigned in-memory snapshot to evaluate_control_totals also fails closed
    unsigned_snap = ControlTotalSnapshot(
        contract_id="aemo-dp",
        data_slice="2024-08-01..2024-08-07",
        captured_at=datetime(2024, 8, 8, 0, 0, tzinfo=UTC),
        totals={"row_count_total": 10.0, "sum_generated_mw": 100.0},
    )
    res_unsigned = evaluate_control_totals(
        control_totals=_sample_contract(),
        input_bindings=_binding(),
        reader=_StubMetricReader(
            target_values={"row_count_total": 10.0, "sum_generated_mw": 100.0}
        ),
        snapshot=unsigned_snap,
    )
    assert res_unsigned.outcome is CheckOutcome.BLOCK
    assert res_unsigned.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
    assert "CONTROL_TOTALS_SNAPSHOT_DIGEST_MISSING" in res_unsigned.reason_codes


def test_evaluate_control_totals_blocks_cross_contract_and_cross_slice_replay() -> None:
    contract = _sample_contract(contract_id="aemo-dp", data_slice="2024-08-01..2024-08-07")
    snap = ControlTotalSnapshot(
        contract_id="aemo-dp",
        data_slice="2024-08-01..2024-08-07",
        captured_at=datetime(2024, 8, 8, 0, 0, tzinfo=UTC),
        totals={"row_count_total": 10.0, "sum_generated_mw": 100.0},
    ).with_computed_digest()
    reader = _StubMetricReader(target_values={"row_count_total": 10.0, "sum_generated_mw": 100.0})

    # 1. Cross-contract binding mismatch
    wrong_contract = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(contract_id="other-contract"),
        reader=reader,
        snapshot=snap,
    )
    assert wrong_contract.outcome is CheckOutcome.BLOCK
    assert wrong_contract.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
    assert "CONTROL_TOTALS_BINDING_MISMATCH" in wrong_contract.reason_codes

    # 2. Cross-slice binding mismatch
    wrong_slice = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(data_slice="2024-04-01..2024-04-07"),
        reader=reader,
        snapshot=snap,
    )
    assert wrong_slice.outcome is CheckOutcome.BLOCK
    assert wrong_slice.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
    assert "CONTROL_TOTALS_BINDING_MISMATCH" in wrong_slice.reason_codes

    # 3. Snapshot bound to another data_slice
    stale_snap = ControlTotalSnapshot(
        contract_id="aemo-dp",
        data_slice="2024-04-01..2024-04-07",
        captured_at=datetime(2024, 4, 8, 0, 0, tzinfo=UTC),
        totals={"row_count_total": 10.0, "sum_generated_mw": 100.0},
    ).with_computed_digest()
    wrong_snap = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=reader,
        snapshot=stale_snap,
    )
    assert wrong_snap.outcome is CheckOutcome.BLOCK
    assert wrong_snap.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
    assert "CONTROL_TOTALS_BINDING_MISMATCH" in wrong_snap.reason_codes


def test_evaluate_control_totals_mandatory_unsupported_driver_blocks_never_passes() -> None:
    contract = _sample_contract()
    snap = ControlTotalSnapshot(
        contract_id="aemo-dp",
        data_slice="2024-08-01..2024-08-07",
        captured_at=datetime(2024, 8, 8, 0, 0, tzinfo=UTC),
        totals={"row_count_total": 10.0, "sum_generated_mw": 100.0},
    ).with_computed_digest()

    # 1. mandatory=True + no reader
    no_reader = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=None,
        snapshot=snap,
        mandatory=True,
    )
    assert no_reader.outcome is CheckOutcome.BLOCK
    assert no_reader.failure_class is CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK

    # 2. mandatory=True + reader missing required metric in supported_metrics
    partial_reader = _StubMetricReader(
        target_values={"row_count_total": 10.0, "sum_generated_mw": 100.0},
        supported_metrics=frozenset({ControlTotalMetricType.ROW_COUNT}),
    )
    unsupported_metric = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=partial_reader,
        snapshot=snap,
        mandatory=True,
    )
    assert unsupported_metric.outcome is CheckOutcome.BLOCK
    assert unsupported_metric.failure_class is CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK

    # 3. mandatory=True + reader raises UnsupportedMetricError dynamically
    raising_reader = _StubMetricReader(
        target_values={"row_count_total": 10.0, "sum_generated_mw": 100.0},
        raise_on_id={"sum_generated_mw": UnsupportedMetricError("SUM not supported by driver")},
    )
    dynamic_unsupported = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=raising_reader,
        snapshot=snap,
        mandatory=True,
    )
    assert dynamic_unsupported.outcome is CheckOutcome.BLOCK
    assert dynamic_unsupported.failure_class is CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK

    # 4. non-mandatory unconfigured contract -> INDETERMINATE (never silent PASS)
    unconfigured = evaluate_control_totals(
        control_totals=None,
        input_bindings=_binding(),
        reader=None,
        mandatory=False,
    )
    assert unconfigured.outcome is CheckOutcome.INDETERMINATE
    assert unconfigured.failure_class is CheckFailureClass.ENVIRONMENT_PRECONDITION


def test_evaluate_control_totals_ratio_zero_denom_rel_tol_zero_baseline_and_nan_fail_closed() -> None:
    contract = _sample_contract(
        expectations=(
            ControlTotalExpectation(
                expectation_id="ratio_check",
                metric_type=ControlTotalMetricType.RATIO_AGGREGATE,
                numerator_column="energy_mwh",
                denominator_column="generated_mw",
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=1e-4,
                expected_value=1.0 / 12.0,
            ),
            ControlTotalExpectation(
                expectation_id="rel_zero_baseline",
                metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                column="net_delta",
                comparison=ComparisonMode.REL_TOL,
                rel_tol=0.05,
                expected_value=0.0,
            ),
        )
    )

    # Zero denominator returns None -> fail closed; zero baseline with non-zero observed -> fail without ZeroDivisionError
    bad_reader = _StubMetricReader(
        target_values={"ratio_check": None, "rel_zero_baseline": 0.5}
    )
    res_fail = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=bad_reader,
    )
    assert res_fail.outcome is CheckOutcome.FAIL
    assert res_fail.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
    assert len(res_fail.pointers) == 2

    # NaN observed value -> fail closed
    nan_reader = _StubMetricReader(
        target_values={"ratio_check": math.nan, "rel_zero_baseline": 0.0}
    )
    res_nan = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=nan_reader,
    )
    assert res_nan.outcome is CheckOutcome.FAIL
    assert res_nan.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH

    # Exact zero matches zero baseline under REL_TOL
    ok_reader = _StubMetricReader(
        target_values={"ratio_check": 1.0 / 12.0, "rel_zero_baseline": 0.0}
    )
    res_ok = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=ok_reader,
    )
    assert res_ok.outcome is CheckOutcome.PASS
    assert res_ok.failure_class is CheckFailureClass.NONE


def test_evaluate_control_totals_redacts_secrets_and_emits_zero_raw_rows() -> None:
    contract = _sample_contract()
    snap = ControlTotalSnapshot(
        contract_id="aemo-dp",
        data_slice="2024-08-01..2024-08-07",
        captured_at=datetime(2024, 8, 8, 0, 0, tzinfo=UTC),
        totals={"row_count_total": 10.0, "sum_generated_mw": 100.0},
    ).with_computed_digest()

    leaky_reader = _StubMetricReader(
        target_values={"row_count_total": 10.0, "sum_generated_mw": 100.0},
        raise_on_id={
            "sum_generated_mw": RuntimeError(
                "Warehouse failed with Authorization: Bearer supersecret_tok_999 and dapi1234567890"
            )
        },
    )
    raw = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=leaky_reader,
        snapshot=snap,
    )
    assert raw.outcome is CheckOutcome.INDETERMINATE
    assert "supersecret_tok_999" not in raw.summary
    assert "dapi1234567890" not in raw.summary

    result = build_check_result(
        check_id="source.recon",
        tier=CheckTier.L1_LOCAL_EXEC,
        outcome=raw.outcome,
        failure_class=raw.failure_class,
        input_bindings=_binding(),
        summary=raw.summary,
        pointers=raw.pointers,
        reason_codes=raw.reason_codes,
        evidence=raw.evidence,
        recorded_at=datetime(2024, 8, 8, 0, 0, tzinfo=UTC),
        duration_ms=5,
    )
    assert not contains_forbidden_sample_keys(result.evidence)
    assert not contains_unredacted_secrets(result.evidence)

    # Also verify PASS/FAIL aggregate evidence contains zero raw row keys
    mismatch_reader = _StubMetricReader(
        target_values={"row_count_total": 20.0, "sum_generated_mw": 200.0}
    )
    raw_mismatch = evaluate_control_totals(
        control_totals=contract,
        input_bindings=_binding(),
        reader=mismatch_reader,
        snapshot=snap,
    )
    mismatch_result = build_check_result(
        check_id="source.recon",
        tier=CheckTier.L1_LOCAL_EXEC,
        outcome=raw_mismatch.outcome,
        failure_class=raw_mismatch.failure_class,
        input_bindings=_binding(),
        summary=raw_mismatch.summary,
        pointers=raw_mismatch.pointers,
        reason_codes=raw_mismatch.reason_codes,
        evidence=raw_mismatch.evidence,
        recorded_at=datetime(2024, 8, 8, 0, 0, tzinfo=UTC),
        duration_ms=5,
    )
    assert mismatch_result.outcome is CheckOutcome.FAIL
    assert not contains_forbidden_sample_keys(mismatch_result.evidence)
    assert not contains_unredacted_secrets(mismatch_result.evidence)
    expectations_ev: list[dict[str, Any]] = mismatch_result.evidence["expectations"]
    assert len(expectations_ev) == 2
    assert expectations_ev[0]["expected_value"] == 10.0
    assert expectations_ev[0]["observed_value"] == 20.0
    assert expectations_ev[0]["abs_delta"] == 10.0
