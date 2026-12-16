"""TDD tests for platform-neutral observation drift models and lazy DuckDB/Parquet drift sensor."""

from __future__ import annotations

from pathlib import Path

import pytest

from semapact.observation.drift import (
    EnumDomainDrift,
    EnumProbeSpec,
    KeyProbeSpec,
    SignProbeSpec,
    UpstreamDriftReport,
    extract_mapped_enum_evidence,
)
from semapact.platforms.duckdb.drift import (
    detect_parquet_drift,
    extract_parquet_enum_evidence,
)


def test_extract_mapped_enum_evidence_is_pure_and_platform_neutral() -> None:
    report = UpstreamDriftReport(
        baseline_dir="/tmp/v1",
        candidate_dir="/tmp/v2",
        tables_added=[],
        tables_removed=[],
        table_diffs=[],
        enum_drifts=[
            EnumDomainDrift(
                table_name="raw_units",
                column_name="DISPATCHTYPE",
                baseline_values=["GENERATOR", "LOAD"],
                candidate_values=["BIDIRECTIONAL", "GENERATOR", "LOAD"],
                values_added=["BIDIRECTIONAL"],
                values_removed=[],
                candidate_value_counts={"BIDIRECTIONAL": 18, "GENERATOR": 400, "LOAD": 30},
            )
        ],
        sign_drifts=[],
        key_multiplicities=[],
        has_structural_drift=False,
        has_semantic_drift=True,
    )
    evidence = extract_mapped_enum_evidence(
        report,
        lineage_map={"dim_facility.dispatch_type": ("raw_units", "DISPATCHTYPE")},
    )
    assert evidence == {"dim_facility.dispatch_type": {"BIDIRECTIONAL", "GENERATOR", "LOAD"}}


def test_detect_parquet_drift_with_duckdb(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    v1_dir = tmp_path / "v1"
    v2_dir = tmp_path / "v2"
    v1_dir.mkdir()
    v2_dir.mkdir()

    con = duckdb.connect(":memory:")
    try:
        con.execute(
            f"""
            COPY (
                SELECT 'U1' AS DUID, 0 AS INTERVENTION, 50.0 AS TOTALCLEARED
            ) TO '{v1_dir / "raw_dispatch.parquet"}' (FORMAT PARQUET)
            """
        )
        con.execute(
            f"""
            COPY (
                SELECT 'U1' AS DUID, 'GENERATOR' AS DISPATCHTYPE
            ) TO '{v1_dir / "raw_units.parquet"}' (FORMAT PARQUET)
            """
        )
        con.execute(
            f"""
            COPY (
                SELECT 'U1' AS DUID, 0 AS INTERVENTION, 50.0 AS TOTALCLEARED, 0.0 AS NEW_COL
                UNION ALL
                SELECT 'B1', 0, -25.0, 0.0
            ) TO '{v2_dir / "raw_dispatch.parquet"}' (FORMAT PARQUET)
            """
        )
        con.execute(
            f"""
            COPY (
                SELECT 'U1' AS DUID, 'GENERATOR' AS DISPATCHTYPE
                UNION ALL
                SELECT 'B1', 'BIDIRECTIONAL'
            ) TO '{v2_dir / "raw_units.parquet"}' (FORMAT PARQUET)
            """
        )
        con.execute(
            f"""
            COPY (
                SELECT '2024-08-01' AS D, 1 AS VER
                UNION ALL
                SELECT '2024-08-01', 2
            ) TO '{v2_dir / "raw_versions.parquet"}' (FORMAT PARQUET)
            """
        )
    finally:
        con.close()

    report = detect_parquet_drift(
        baseline_dir=v1_dir,
        candidate_dir=v2_dir,
        enum_probes=[EnumProbeSpec(table_name="raw_units", column_name="DISPATCHTYPE")],
        sign_probes=[
            SignProbeSpec(
                table_name="raw_dispatch",
                column_name="TOTALCLEARED",
                filter_sql="CAST(INTERVENTION AS INTEGER) = 0",
            )
        ],
        key_probes=[KeyProbeSpec(table_name="raw_versions", key_columns=["D"])],
    )
    assert report.has_structural_drift is True
    assert report.has_semantic_drift is True
    assert report.tables_added == ["raw_versions"]
    assert report.enum_drifts[0].values_added == ["BIDIRECTIONAL"]
    assert report.sign_drifts[0].negative_regime_emerged is True
    assert report.key_multiplicities[0].duplication_factor == pytest.approx(2.0)

    ev = extract_parquet_enum_evidence(
        v2_dir,
        lineage_map={"fact.dispatch_type": ("raw_units", "DISPATCHTYPE")},
    )
    assert ev == {"fact.dispatch_type": {"GENERATOR", "BIDIRECTIONAL"}}
