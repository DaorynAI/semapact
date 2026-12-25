"""Lazy read-only DuckDB adapter for Public Control-Totals reconciliation."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any

from semapact.exceptions import ValidationError
from semapact.utils.deterministic import canonical_compact_json
from semapact.verification.control_totals import (
    ControlTotalExpectation,
    ControlTotalMetricType,
    ControlTotalsContract,
    assert_readonly_select_sql,
    build_control_total_select_sql,
)
from semapact.verification.source_recon import MetricObservation


def _open_readonly_duckdb(path: Path) -> Any:
    try:
        import duckdb
    except ImportError as exc:  # pragma: no cover - optional dependency guard
        raise ImportError(
            "DuckDBControlTotalsReader requires the optional 'duckdb' package. "
            "Install it with `pip install semapact[duckdb]` or `uv add duckdb`."
        ) from exc
    if not path.exists():
        raise FileNotFoundError(f"DuckDB database file does not exist: {path}")
    return duckdb.connect(str(path), read_only=True)


class DuckDBControlTotalsReader:
    """Read-only scalar aggregate reader backed by DuckDB (file read_only=True or connection)."""

    driver_name: str = "duckdb"
    supported_metrics: frozenset[ControlTotalMetricType] = frozenset(ControlTotalMetricType)

    def __init__(
        self,
        *,
        duckdb_path: str | Path | None = None,
        connection: Any | None = None,
    ) -> None:
        if (duckdb_path is None) == (connection is None):
            raise ValidationError(
                "DuckDBControlTotalsReader requires exactly one of 'duckdb_path' or 'connection'"
            )
        self._duckdb_path = Path(duckdb_path) if duckdb_path is not None else None
        self._connection = connection

    def read_target_metric(
        self,
        contract: ControlTotalsContract,
        expectation: ControlTotalExpectation,
    ) -> MetricObservation:
        sql = build_control_total_select_sql(
            contract,
            expectation,
            quote_char='"',
            for_reference=False,
        )
        asset = expectation.target_asset or contract.target_asset
        return self._execute_metric(
            sql=sql,
            asset=asset,
            metric_type=expectation.metric_type,
            query_role="target",
        )

    def read_reference_metric(
        self,
        contract: ControlTotalsContract,
        expectation: ControlTotalExpectation,
    ) -> MetricObservation:
        if expectation.reference_source is None:
            raise ValidationError(
                f"Expectation '{expectation.expectation_id}' does not define reference_source"
            )
        sql = build_control_total_select_sql(
            contract,
            expectation,
            quote_char='"',
            for_reference=True,
        )
        metric_type = expectation.reference_source.metric_type or expectation.metric_type
        return self._execute_metric(
            sql=sql,
            asset=expectation.reference_source.asset,
            metric_type=metric_type,
            query_role="reference",
        )

    def execute_readonly_scalar(self, sql: str) -> float | None:
        """Execute one validated read-only SELECT statement and return its single scalar value."""
        safe_sql = assert_readonly_select_sql(sql)
        owned_con: Any | None = None
        con = self._connection
        try:
            if con is None:
                if self._duckdb_path is None:
                    raise ValidationError("DuckDBControlTotalsReader has no connection or duckdb_path")
                owned_con = _open_readonly_duckdb(self._duckdb_path)
                con = owned_con
            rows = con.execute(safe_sql).fetchmany(2)
        finally:
            if owned_con is not None:
                owned_con.close()

        if not rows:
            return None
        if len(rows) > 1 or len(rows[0]) != 1:
            raise RuntimeError(
                "Read-only control-totals query must return a single scalar row and column"
            )
        raw_val = rows[0][0]
        if raw_val is None:
            return None
        numeric = float(raw_val)
        return numeric

    def _execute_metric(
        self,
        *,
        sql: str,
        asset: str,
        metric_type: ControlTotalMetricType,
        query_role: str,
    ) -> MetricObservation:
        value = self.execute_readonly_scalar(sql)
        fingerprint_payload = {
            "driver": self.driver_name,
            "query_role": query_role,
            "asset": asset,
            "metric_type": metric_type.value,
            "sql_sha256": hashlib.sha256(sql.encode("utf-8")).hexdigest(),
            "value": value if (value is not None and math.isfinite(value)) else repr(value),
        }
        digest = hashlib.sha256(
            canonical_compact_json(fingerprint_payload).encode("utf-8")
        ).hexdigest()
        return MetricObservation(
            value=value,
            observation_fingerprint=f"sha256:{digest}",
            driver_name=self.driver_name,
            metadata={
                "asset": asset,
                "query_role": query_role,
                "metric_type": metric_type.value,
            },
        )
