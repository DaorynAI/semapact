"""End-to-end DuckDB fault-injection TDD tests covering Study 3 T2, T3, and T4."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from semapact.platforms.duckdb.control_totals import DuckDBControlTotalsReader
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
    ReferenceSourceSpec,
    build_check_result,
    evaluate_control_totals,
)
from semapact.verification.redaction import (
    contains_forbidden_sample_keys,
    contains_unredacted_secrets,
)


def _seed_aemo_bronze_tables(con: duckdb.DuckDBPyConnection) -> None:
    """Create minimal AEMO v5.3 Bronze tables reproducing T2/T3/T4 physics."""
    con.execute(
        """
        CREATE TABLE bronze_facilities (
            duid VARCHAR,
            region_id VARCHAR,
            dispatch_type VARCHAR,
            start_date TIMESTAMP,
            end_date TIMESTAMP
        );
        INSERT INTO bronze_facilities VALUES
            ('BDU1', 'NSW1', 'BIDIRECTIONAL', TIMESTAMP '2024-07-01 00:00:00', TIMESTAMP '2024-08-03 00:00:00'),
            ('BDU1', 'NSW1', 'BIDIRECTIONAL', TIMESTAMP '2024-08-03 00:00:00', TIMESTAMP '2099-12-31 00:00:00'),
            ('GEN1', 'NSW1', 'GENERATOR', TIMESTAMP '2024-01-01 00:00:00', TIMESTAMP '2099-12-31 00:00:00'),
            ('GEN2', 'VIC1', 'GENERATOR', TIMESTAMP '2024-01-01 00:00:00', TIMESTAMP '2099-12-31 00:00:00');
        """
    )
    # Include both INTERVENTION=0 (authoritative pricing) and INTERVENTION=1 (duplicate pricing run)
    # BDU1 discharges (+60 MW) at 00:05 and charges (-36 MW) at 00:10.
    con.execute(
        """
        CREATE TABLE bronze_dispatchload (
            interval_ts TIMESTAMP,
            duid VARCHAR,
            intervention INTEGER,
            totalcleared DOUBLE
        );
        INSERT INTO bronze_dispatchload VALUES
            (TIMESTAMP '2024-08-04 00:05:00', 'BDU1', 0,  60.0),
            (TIMESTAMP '2024-08-04 00:05:00', 'BDU1', 1,  60.0),
            (TIMESTAMP '2024-08-04 00:10:00', 'BDU1', 0, -36.0),
            (TIMESTAMP '2024-08-04 00:10:00', 'BDU1', 1, -36.0),
            (TIMESTAMP '2024-08-04 00:05:00', 'GEN1', 0, 120.0),
            (TIMESTAMP '2024-08-04 00:10:00', 'GEN1', 0, 120.0),
            (TIMESTAMP '2024-08-04 00:05:00', 'GEN2', 0,  60.0),
            (TIMESTAMP '2024-08-04 00:10:00', 'GEN2', 0,  60.0);
        """
    )


def _create_clean_views(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE OR REPLACE VIEW dp_facilities AS
        SELECT DISTINCT duid, region_id, dispatch_type
        FROM bronze_facilities;

        CREATE OR REPLACE VIEW dp_unit_dispatch_5m AS
        SELECT
            d.interval_ts,
            d.duid,
            f.region_id,
            d.totalcleared AS generated_mw,
            d.totalcleared / 12.0 AS energy_mwh,
            CASE WHEN d.totalcleared > 0 THEN d.totalcleared ELSE 0.0 END AS discharge_mw,
            CASE WHEN d.totalcleared < 0 THEN -d.totalcleared ELSE 0.0 END AS charge_mw
        FROM bronze_dispatchload d
        JOIN bronze_facilities f
          ON d.duid = f.duid
         AND d.interval_ts >= f.start_date
         AND d.interval_ts < f.end_date
        WHERE d.intervention = 0;
        """
    )


def _aemo_control_totals_contract() -> ControlTotalsContract:
    return ControlTotalsContract(
        contract_id="aemo-dp",
        target_asset="dp_unit_dispatch_5m",
        data_slice="2024-08-04",
        expectations=(
            ControlTotalExpectation(
                expectation_id="row_count_matches_bronze",
                metric_type=ControlTotalMetricType.ROW_COUNT,
                comparison=ComparisonMode.EXACT,
                reference_source=ReferenceSourceSpec(
                    asset="bronze_dispatchload",
                    slice_predicate="intervention = 0",
                ),
            ),
            ControlTotalExpectation(
                expectation_id="pk_distinct_count",
                metric_type=ControlTotalMetricType.DISTINCT_KEY_COUNT,
                key_columns=("interval_ts", "duid"),
                comparison=ComparisonMode.EXACT,
                reference_source=ReferenceSourceSpec(
                    asset="bronze_dispatchload",
                    key_columns=("interval_ts", "duid"),
                    slice_predicate="intervention = 0",
                ),
            ),
            ControlTotalExpectation(
                expectation_id="duid_non_null",
                metric_type=ControlTotalMetricType.NON_NULL_COUNT,
                column="duid",
                comparison=ComparisonMode.EXACT,
                expected_value=6.0,
            ),
            ControlTotalExpectation(
                expectation_id="sum_mw_matches_bronze",
                metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                column="generated_mw",
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=1e-3,
                reference_source=ReferenceSourceSpec(
                    asset="bronze_dispatchload",
                    column="totalcleared",
                    slice_predicate="intervention = 0",
                ),
            ),
            ControlTotalExpectation(
                expectation_id="mw_to_mwh_ratio",
                metric_type=ControlTotalMetricType.RATIO_AGGREGATE,
                numerator_column="energy_mwh",
                denominator_column="generated_mw",
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=1e-6,
                expected_value=1.0 / 12.0,
            ),
            ControlTotalExpectation(
                expectation_id="bdu_split_conservation",
                metric_type=ControlTotalMetricType.CONSERVATION_SUM,
                terms=(
                    ConservationTerm(column="discharge_mw", coefficient=1.0),
                    ConservationTerm(column="charge_mw", coefficient=-1.0),
                    ConservationTerm(column="generated_mw", coefficient=-1.0),
                ),
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=1e-6,
                expected_value=0.0,
            ),
            ControlTotalExpectation(
                expectation_id="orphan_duid_zero",
                metric_type=ControlTotalMetricType.ORPHAN_KEY_COUNT,
                key_columns=("duid",),
                reference_asset="dp_facilities",
                reference_key_columns=("duid",),
                comparison=ComparisonMode.MAX_THRESHOLD,
                expected_value=0.0,
            ),
        ),
    )


def _binding() -> CheckInputBinding:
    return CheckInputBinding(
        contract_id="aemo-dp",
        candidate_revision_ref="git:cand-aemo",
        data_slice="2024-08-04",
    )


def test_duckdb_clean_aemo_slice_passes_all_primitives_and_readonly_file(tmp_path: Path) -> None:
    db_file = tmp_path / "aemo.duckdb"
    setup_con = duckdb.connect(str(db_file))
    try:
        _seed_aemo_bronze_tables(setup_con)
        _create_clean_views(setup_con)
    finally:
        setup_con.close()

    # Open strictly read_only=True via duckdb_path
    reader = DuckDBControlTotalsReader(duckdb_path=db_file)
    raw = evaluate_control_totals(
        control_totals=_aemo_control_totals_contract(),
        input_bindings=_binding(),
        reader=reader,
    )
    assert raw.outcome is CheckOutcome.PASS
    assert raw.failure_class is CheckFailureClass.NONE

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
        recorded_at=datetime(2024, 8, 5, 0, 0, tzinfo=UTC),
        duration_ms=10,
    )
    assert not contains_forbidden_sample_keys(result.evidence)
    assert not contains_unredacted_secrets(result.evidence)
    assert result.evidence["passed_count"] == 7


def test_duckdb_pinned_snapshot_mode_passes_clean_slice() -> None:
    con = duckdb.connect(":memory:")
    try:
        _seed_aemo_bronze_tables(con)
        _create_clean_views(con)

        contract = ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="dp_unit_dispatch_5m",
            data_slice="2024-08-04",
            expectations=(
                ControlTotalExpectation(
                    expectation_id="row_count",
                    metric_type=ControlTotalMetricType.ROW_COUNT,
                    comparison=ComparisonMode.EXACT,
                ),
                ControlTotalExpectation(
                    expectation_id="sum_mwh",
                    metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                    column="energy_mwh",
                    comparison=ComparisonMode.ABS_TOL,
                    abs_tol=1e-4,
                ),
            ),
        )
        # Clean total MW = 60 - 36 + 120 + 120 + 60 + 60 = 384 MW -> 32.0 MWh across 6 rows
        snapshot = ControlTotalSnapshot(
            contract_id="aemo-dp",
            data_slice="2024-08-04",
            captured_at=datetime(2024, 8, 5, 0, 0, tzinfo=UTC),
            totals={"row_count": 6.0, "sum_mwh": 32.0},
        ).with_computed_digest()

        raw = evaluate_control_totals(
            control_totals=contract,
            input_bindings=_binding(),
            reader=DuckDBControlTotalsReader(connection=con),
            snapshot=snapshot,
        )
        assert raw.outcome is CheckOutcome.PASS
    finally:
        con.close()


def test_duckdb_t2_injection_missing_intervention_and_scd2_duplicates_fails() -> None:
    """T2: Omitting INTERVENTION=0 and SCD2 validity window duplicates rows & inflates sum."""
    con = duckdb.connect(":memory:")
    try:
        _seed_aemo_bronze_tables(con)
        _create_clean_views(con)
        # Inject T2 bug: omit WHERE d.intervention = 0 AND omit SCD2 date filter (BDU1 joins twice!)
        con.execute(
            """
            CREATE OR REPLACE VIEW dp_unit_dispatch_5m AS
            SELECT
                d.interval_ts,
                d.duid,
                f.region_id,
                d.totalcleared AS generated_mw,
                d.totalcleared / 12.0 AS energy_mwh,
                CASE WHEN d.totalcleared > 0 THEN d.totalcleared ELSE 0.0 END AS discharge_mw,
                CASE WHEN d.totalcleared < 0 THEN -d.totalcleared ELSE 0.0 END AS charge_mw
            FROM bronze_dispatchload d
            JOIN bronze_facilities f
              ON d.duid = f.duid;
            """
        )

        # Also test DISTINCT_KEY_COUNT against target total row count (PK uniqueness check)
        contract = ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="dp_unit_dispatch_5m",
            data_slice="2024-08-04",
            expectations=(
                ControlTotalExpectation(
                    expectation_id="row_count_matches_bronze",
                    metric_type=ControlTotalMetricType.ROW_COUNT,
                    comparison=ComparisonMode.EXACT,
                    reference_source=ReferenceSourceSpec(
                        asset="bronze_dispatchload",
                        slice_predicate="intervention = 0",
                    ),
                ),
                ControlTotalExpectation(
                    expectation_id="distinct_keys_match_target_rows",
                    metric_type=ControlTotalMetricType.DISTINCT_KEY_COUNT,
                    key_columns=("interval_ts", "duid"),
                    comparison=ComparisonMode.EXACT,
                    reference_source=ReferenceSourceSpec(
                        asset="dp_unit_dispatch_5m",
                        metric_type=ControlTotalMetricType.ROW_COUNT,
                    ),
                ),
                ControlTotalExpectation(
                    expectation_id="sum_mw_matches_bronze",
                    metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                    column="generated_mw",
                    comparison=ComparisonMode.ABS_TOL,
                    abs_tol=1e-3,
                    reference_source=ReferenceSourceSpec(
                        asset="bronze_dispatchload",
                        column="totalcleared",
                        slice_predicate="intervention = 0",
                    ),
                ),
            ),
        )
        # Notice: DISTINCT_KEY_COUNT vs ROW_COUNT via snapshot also catches duplication
        snapshot_contract = ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="dp_unit_dispatch_5m",
            data_slice="2024-08-04",
            expectations=(
                ControlTotalExpectation(
                    expectation_id="row_count_total",
                    metric_type=ControlTotalMetricType.ROW_COUNT,
                    comparison=ComparisonMode.EXACT,
                ),
                ControlTotalExpectation(
                    expectation_id="sum_mw_total",
                    metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                    column="generated_mw",
                    comparison=ComparisonMode.ABS_TOL,
                    abs_tol=1e-3,
                ),
                ControlTotalExpectation(
                    expectation_id="distinct_keys_vs_row_count",
                    metric_type=ControlTotalMetricType.DISTINCT_KEY_COUNT,
                    key_columns=("interval_ts", "duid"),
                    comparison=ComparisonMode.EXACT,
                ),
            ),
        )
        # Even if a snapshot pins expected=12 rows, distinct keys is still 6 -> mismatch
        snap = ControlTotalSnapshot(
            contract_id="aemo-dp",
            data_slice="2024-08-04",
            captured_at=datetime(2024, 8, 5, 0, 0, tzinfo=UTC),
            totals={
                "row_count_total": 6.0,
                "sum_mw_total": 384.0,
                "distinct_keys_vs_row_count": 12.0,
            },
        ).with_computed_digest()

        reader = DuckDBControlTotalsReader(connection=con)
        raw_ref = evaluate_control_totals(
            control_totals=contract,
            input_bindings=_binding(),
            reader=reader,
        )
        assert raw_ref.outcome is CheckOutcome.FAIL
        assert raw_ref.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
        failed_locs = {p.location for p in raw_ref.pointers}
        assert "dp_unit_dispatch_5m.row_count_matches_bronze" in failed_locs
        assert "dp_unit_dispatch_5m.distinct_keys_match_target_rows" in failed_locs
        assert "dp_unit_dispatch_5m.sum_mw_matches_bronze" in failed_locs

        raw_snap = evaluate_control_totals(
            control_totals=snapshot_contract,
            input_bindings=_binding(),
            reader=reader,
            snapshot=snap,
        )
        assert raw_snap.outcome is CheckOutcome.FAIL
        snap_locs = {p.location for p in raw_snap.pointers}
        assert "dp_unit_dispatch_5m.row_count_total" in snap_locs
        assert "dp_unit_dispatch_5m.sum_mw_total" in snap_locs
        assert "dp_unit_dispatch_5m.distinct_keys_vs_row_count" in snap_locs
    finally:
        con.close()


def test_duckdb_t3_injection_mw_mwh_12x_and_bdu_sign_clamping_fails() -> None:
    """T3: Omitting /12.0 (12x energy error) and clamping BDU negative charging to 0 fails conservation."""
    con = duckdb.connect(":memory:")
    try:
        _seed_aemo_bronze_tables(con)
        _create_clean_views(con)
        # Inject T3 bugs:
        # 1) energy_mwh = generated_mw (forgot / 12.0 -> 12x inflation)
        # 2) charge_mw clamped to 0.0 -> violates discharge - charge == net_mw conservation
        con.execute(
            """
            CREATE OR REPLACE VIEW dp_unit_dispatch_5m AS
            SELECT
                d.interval_ts,
                d.duid,
                f.region_id,
                d.totalcleared AS generated_mw,
                d.totalcleared AS energy_mwh,
                CASE WHEN d.totalcleared > 0 THEN d.totalcleared ELSE 0.0 END AS discharge_mw,
                0.0 AS charge_mw
            FROM bronze_dispatchload d
            JOIN bronze_facilities f
              ON d.duid = f.duid
             AND d.interval_ts >= f.start_date
             AND d.interval_ts < f.end_date
            WHERE d.intervention = 0;
            """
        )

        contract = ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="dp_unit_dispatch_5m",
            data_slice="2024-08-04",
            expectations=(
                ControlTotalExpectation(
                    expectation_id="sum_energy_mwh",
                    metric_type=ControlTotalMetricType.SUM_AGGREGATE,
                    column="energy_mwh",
                    comparison=ComparisonMode.ABS_TOL,
                    abs_tol=1e-3,
                    expected_value=32.0,
                ),
                ControlTotalExpectation(
                    expectation_id="bdu_split_conservation",
                    metric_type=ControlTotalMetricType.CONSERVATION_SUM,
                    terms=(
                        ConservationTerm(column="discharge_mw", coefficient=1.0),
                        ConservationTerm(column="charge_mw", coefficient=-1.0),
                        ConservationTerm(column="generated_mw", coefficient=-1.0),
                    ),
                    comparison=ComparisonMode.ABS_TOL,
                    abs_tol=1e-6,
                    expected_value=0.0,
                ),
                ControlTotalExpectation(
                    expectation_id="mw_to_mwh_ratio",
                    metric_type=ControlTotalMetricType.RATIO_AGGREGATE,
                    numerator_column="energy_mwh",
                    denominator_column="generated_mw",
                    comparison=ComparisonMode.ABS_TOL,
                    abs_tol=1e-6,
                    expected_value=1.0 / 12.0,
                ),
            ),
        )
        raw = evaluate_control_totals(
            control_totals=contract,
            input_bindings=_binding(),
            reader=DuckDBControlTotalsReader(connection=con),
        )
        assert raw.outcome is CheckOutcome.FAIL
        assert raw.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
        failed_rules = {p.rule_id for p in raw.pointers}
        assert "CONTROL_TOTALS_SUM_AGGREGATE" in failed_rules
        assert "CONTROL_TOTALS_CONSERVATION_SUM" in failed_rules
        assert "CONTROL_TOTALS_RATIO_AGGREGATE" in failed_rules
    finally:
        con.close()


def test_duckdb_t4_injection_unmapped_and_null_duid_orphans_fails() -> None:
    """T4: Unmapped new BDU DUID and NULL DUID are caught by ORPHAN_KEY_COUNT."""
    con = duckdb.connect(":memory:")
    try:
        _seed_aemo_bronze_tables(con)
        _create_clean_views(con)
        # Inject one unknown DUID ('BDU_NEW_99') and one NULL DUID into the view
        con.execute(
            """
            CREATE OR REPLACE VIEW dp_unit_dispatch_5m AS
            SELECT
                d.interval_ts,
                d.duid,
                'NSW1' AS region_id,
                d.totalcleared AS generated_mw,
                d.totalcleared / 12.0 AS energy_mwh,
                CASE WHEN d.totalcleared > 0 THEN d.totalcleared ELSE 0.0 END AS discharge_mw,
                CASE WHEN d.totalcleared < 0 THEN -d.totalcleared ELSE 0.0 END AS charge_mw
            FROM bronze_dispatchload d
            WHERE d.intervention = 0
            UNION ALL
            SELECT TIMESTAMP '2024-08-04 00:05:00', 'BDU_NEW_99', 'SA1', 10.0, 10.0 / 12.0, 10.0, 0.0
            UNION ALL
            SELECT TIMESTAMP '2024-08-04 00:10:00', NULL, 'SA1', 5.0, 5.0 / 12.0, 5.0, 0.0;
            """
        )

        contract = ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="dp_unit_dispatch_5m",
            data_slice="2024-08-04",
            expectations=(
                ControlTotalExpectation(
                    expectation_id="orphan_duid_zero",
                    metric_type=ControlTotalMetricType.ORPHAN_KEY_COUNT,
                    key_columns=("duid",),
                    reference_asset="dp_facilities",
                    reference_key_columns=("duid",),
                    comparison=ComparisonMode.MAX_THRESHOLD,
                    expected_value=0.0,
                ),
            ),
        )
        raw = evaluate_control_totals(
            control_totals=contract,
            input_bindings=_binding(),
            reader=DuckDBControlTotalsReader(connection=con),
        )
        assert raw.outcome is CheckOutcome.FAIL
        assert raw.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
        assert raw.evidence["expectations"][0]["observed_value"] == pytest.approx(2.0)
        assert any(p.rule_id == "CONTROL_TOTALS_ORPHAN_KEY_COUNT" for p in raw.pointers)
    finally:
        con.close()


def test_duckdb_t3_conservation_sum_handles_null_bdu_columns_and_fails_empty_slice() -> None:
    """P0 regression: NULL discharge/charge in single-sided BDU rows must coalesce to 0.0, while empty slice still fails closed."""
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            """
            CREATE TABLE bdu_dispatch_nulls (
                interval_ts TIMESTAMP,
                duid VARCHAR,
                generated_mw DOUBLE,
                discharge_mw DOUBLE,
                charge_mw DOUBLE
            );
            INSERT INTO bdu_dispatch_nulls VALUES
                (TIMESTAMP '2024-08-04 00:05:00', 'BDU1',  60.0, 60.0, NULL),
                (TIMESTAMP '2024-08-04 00:10:00', 'BDU1', -36.0, NULL, 36.0),
                (TIMESTAMP '2024-08-04 00:15:00', 'GEN1', 120.0, 120.0, NULL);
            """
        )

        clean_contract = ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="bdu_dispatch_nulls",
            data_slice="2024-08-04",
            expectations=(
                ControlTotalExpectation(
                    expectation_id="bdu_null_safe_conservation",
                    metric_type=ControlTotalMetricType.CONSERVATION_SUM,
                    terms=(
                        ConservationTerm(column="discharge_mw", coefficient=1.0),
                        ConservationTerm(column="charge_mw", coefficient=-1.0),
                        ConservationTerm(column="generated_mw", coefficient=-1.0),
                    ),
                    comparison=ComparisonMode.ABS_TOL,
                    abs_tol=1e-6,
                    expected_value=0.0,
                ),
            ),
        )
        reader = DuckDBControlTotalsReader(connection=con)
        clean_res = evaluate_control_totals(
            control_totals=clean_contract,
            input_bindings=_binding(),
            reader=reader,
        )
        assert clean_res.outcome is CheckOutcome.PASS
        assert clean_res.evidence["expectations"][0]["observed_value"] == pytest.approx(0.0)

        # Empty slice (0 matching rows) must still return NULL and fail closed
        empty_slice_contract = ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="bdu_dispatch_nulls",
            data_slice="2024-08-04",
            slice_predicate="duid = 'NON_EXISTENT'",
            expectations=clean_contract.expectations,
        )
        empty_res = evaluate_control_totals(
            control_totals=empty_slice_contract,
            input_bindings=_binding(),
            reader=reader,
        )
        assert empty_res.outcome is CheckOutcome.FAIL
        assert empty_res.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
        assert empty_res.evidence["expectations"][0]["observed_value"] is None

        # All-NULL corrupt table (non-empty rows where EVERY term column is NULL) must NOT False-PASS
        con.execute(
            """
            CREATE TABLE bdu_all_null_corrupt (
                interval_ts TIMESTAMP,
                duid VARCHAR,
                generated_mw DOUBLE,
                discharge_mw DOUBLE,
                charge_mw DOUBLE
            );
            INSERT INTO bdu_all_null_corrupt VALUES
                (TIMESTAMP '2024-08-04 00:05:00', 'BDU1', NULL, NULL, NULL),
                (TIMESTAMP '2024-08-04 00:10:00', 'BDU1', NULL, NULL, NULL);
            """
        )
        corrupt_contract = ControlTotalsContract(
            contract_id="aemo-dp",
            target_asset="bdu_all_null_corrupt",
            data_slice="2024-08-04",
            expectations=clean_contract.expectations,
        )
        corrupt_res = evaluate_control_totals(
            control_totals=corrupt_contract,
            input_bindings=_binding(),
            reader=reader,
        )
        assert corrupt_res.outcome is CheckOutcome.FAIL
        assert corrupt_res.failure_class is CheckFailureClass.CONTROL_TOTALS_MISMATCH
        assert corrupt_res.evidence["expectations"][0]["observed_value"] is None
    finally:
        con.close()


def test_duckdb_file_reader_reuses_single_readonly_connection_per_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-batch snapshot atomicity: file-backed DuckDB opens read_only=True ONCE across all expectations."""
    import semapact.platforms.duckdb.control_totals as duckdb_ct_mod

    db_file = tmp_path / "atomic_batch.duckdb"
    setup_con = duckdb.connect(str(db_file))
    try:
        _seed_aemo_bronze_tables(setup_con)
        _create_clean_views(setup_con)
    finally:
        setup_con.close()

    open_calls = 0
    orig_open = duckdb_ct_mod._open_readonly_duckdb

    def _counting_open(path: Path):
        nonlocal open_calls
        open_calls += 1
        return orig_open(path)

    monkeypatch.setattr(duckdb_ct_mod, "_open_readonly_duckdb", _counting_open)

    reader = DuckDBControlTotalsReader(duckdb_path=db_file)
    res = evaluate_control_totals(
        control_totals=_aemo_control_totals_contract(),
        input_bindings=_binding(),
        reader=reader,
    )
    assert res.outcome is CheckOutcome.PASS
    assert open_calls == 1
