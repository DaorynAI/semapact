"""Lazy DuckDB/Parquet read-only upstream drift sensor adapter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from semapact.observation.drift import (
    EnumDomainDrift,
    EnumProbeSpec,
    KeyMultiplicityDrift,
    KeyProbeSpec,
    SignProbeSpec,
    SignRegimeDrift,
    TableSchemaDiff,
    UpstreamDriftReport,
)


def _connect_duckdb_memory() -> Any:
    try:
        import duckdb
    except ImportError as exc:  # pragma: no cover - optional dependency guard
        raise ImportError(
            "The DuckDB platform adapter requires the optional 'duckdb' package. "
            "Install it with `pip install semapact[duckdb]` or `uv add duckdb`."
        ) from exc
    return duckdb.connect(":memory:")


def _discover_parquet_tables(raw_dir: Path) -> dict[str, Path]:
    if not raw_dir.is_dir():
        raise FileNotFoundError(f"Raw Parquet directory does not exist: {raw_dir}")
    tables = {p.stem.lower(): p for p in sorted(raw_dir.glob("*.parquet"))}
    if not tables:
        raise FileNotFoundError(f"No .parquet files found in {raw_dir}")
    return tables


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _describe_parquet(con: Any, parquet_path: Path) -> list[tuple[str, str]]:
    escaped = str(parquet_path.resolve()).replace("'", "''")
    rows = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{escaped}')").fetchall()  # noqa: S608
    return [(str(r[0]), str(r[1])) for r in rows]


def _query_enum_counts(
    con: Any,
    parquet_path: Path,
    column_name: str,
    filter_sql: str | None = None,
) -> dict[str, int]:
    escaped = str(parquet_path.resolve()).replace("'", "''")
    quoted_col = _quote_ident(column_name)
    where_clause = (
        f"WHERE {filter_sql} AND {quoted_col} IS NOT NULL"
        if filter_sql
        else f"WHERE {quoted_col} IS NOT NULL"
    )
    rows = con.execute(
        f"""
        SELECT CAST({quoted_col} AS VARCHAR) AS val, COUNT(*) AS cnt
        FROM read_parquet('{escaped}')
        {where_clause}
        GROUP BY 1
        ORDER BY 1
        """  # noqa: S608
    ).fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


def _query_sign_stats(
    con: Any,
    parquet_path: Path,
    column_name: str,
    filter_sql: str | None = None,
) -> tuple[float | None, int]:
    escaped = str(parquet_path.resolve()).replace("'", "''")
    quoted_col = _quote_ident(column_name)
    where_clause = f"WHERE {filter_sql}" if filter_sql else ""
    row = con.execute(
        f"""
        SELECT
            MIN(CAST({quoted_col} AS DOUBLE)) AS min_val,
            COALESCE(SUM(CASE WHEN CAST({quoted_col} AS DOUBLE) < 0 THEN 1 ELSE 0 END), 0) AS neg_rows
        FROM read_parquet('{escaped}')
        {where_clause}
        """  # noqa: S608
    ).fetchone()
    if row is None:
        return None, 0
    min_val = float(row[0]) if row[0] is not None else None
    return min_val, int(row[1])


def _query_key_multiplicity(
    con: Any,
    parquet_path: Path,
    key_columns: Sequence[str],
    filter_sql: str | None = None,
) -> tuple[int, int]:
    escaped = str(parquet_path.resolve()).replace("'", "''")
    where_clause = f"WHERE {filter_sql}" if filter_sql else ""
    quoted_cols = ", ".join(_quote_ident(c) for c in key_columns)
    row = con.execute(
        f"""
        WITH base AS (
            SELECT {quoted_cols}
            FROM read_parquet('{escaped}')
            {where_clause}
        )
        SELECT
            (SELECT COUNT(*) FROM base) AS total_rows,
            (SELECT COUNT(*) FROM (SELECT DISTINCT {quoted_cols} FROM base)) AS distinct_keys
        """  # noqa: S608
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row[0]), int(row[1])


def detect_parquet_drift(
    baseline_dir: Path,
    candidate_dir: Path,
    *,
    enum_probes: Sequence[EnumProbeSpec] = (),
    sign_probes: Sequence[SignProbeSpec] = (),
    key_probes: Sequence[KeyProbeSpec] = (),
) -> UpstreamDriftReport:
    """Compare read-only baseline vs. candidate Parquet snapshots for structural and semantic drift."""
    base_tables = _discover_parquet_tables(baseline_dir)
    cand_tables = _discover_parquet_tables(candidate_dir)

    tables_added = sorted(set(cand_tables) - set(base_tables))
    tables_removed = sorted(set(base_tables) - set(cand_tables))
    common_tables = sorted(set(base_tables) & set(cand_tables))

    table_diffs: list[TableSchemaDiff] = []
    enum_drifts: list[EnumDomainDrift] = []
    sign_drifts: list[SignRegimeDrift] = []
    key_multiplicities: list[KeyMultiplicityDrift] = []

    con = _connect_duckdb_memory()
    try:
        for tbl in common_tables:
            b_cols = _describe_parquet(con, base_tables[tbl])
            c_cols = _describe_parquet(con, cand_tables[tbl])
            b_map = dict(b_cols)
            c_map = dict(c_cols)

            cols_added = [name for name, _ in c_cols if name not in b_map]
            cols_removed = [name for name, _ in b_cols if name not in c_map]
            type_changes = {
                name: (b_map[name], c_map[name])
                for name in b_map
                if name in c_map and b_map[name] != c_map[name]
            }
            common_b_order = [name for name, _ in b_cols if name in c_map]
            common_c_order = [name for name, _ in c_cols if name in b_map]
            order_changed = common_b_order != common_c_order

            if cols_added or cols_removed or type_changes or order_changed:
                table_diffs.append(
                    TableSchemaDiff(
                        table_name=tbl,
                        columns_added=cols_added,
                        columns_removed=cols_removed,
                        column_type_changes=type_changes,
                        column_order_changed=order_changed,
                    )
                )

        for eprobe in enum_probes:
            tbl = eprobe.table_name.lower()
            if tbl not in cand_tables:
                continue
            cand_counts = _query_enum_counts(con, cand_tables[tbl], eprobe.column_name, eprobe.filter_sql)
            base_counts = (
                _query_enum_counts(con, base_tables[tbl], eprobe.column_name, eprobe.filter_sql)
                if tbl in base_tables
                else {}
            )
            b_vals = sorted(base_counts.keys())
            c_vals = sorted(cand_counts.keys())
            enum_drifts.append(
                EnumDomainDrift(
                    table_name=tbl,
                    column_name=eprobe.column_name,
                    baseline_values=b_vals,
                    candidate_values=c_vals,
                    values_added=sorted(set(c_vals) - set(b_vals)),
                    values_removed=sorted(set(b_vals) - set(c_vals)),
                    candidate_value_counts=cand_counts,
                )
            )

        for sprobe in sign_probes:
            tbl = sprobe.table_name.lower()
            if tbl not in cand_tables:
                continue
            c_min, c_neg = _query_sign_stats(con, cand_tables[tbl], sprobe.column_name, sprobe.filter_sql)
            if tbl in base_tables:
                b_min, b_neg = _query_sign_stats(con, base_tables[tbl], sprobe.column_name, sprobe.filter_sql)
            else:
                b_min, b_neg = None, 0
            sign_drifts.append(
                SignRegimeDrift(
                    table_name=tbl,
                    column_name=sprobe.column_name,
                    filter_sql=sprobe.filter_sql,
                    baseline_min=b_min,
                    candidate_min=c_min,
                    baseline_negative_rows=b_neg,
                    candidate_negative_rows=c_neg,
                    negative_regime_emerged=(b_neg == 0 and c_neg > 0),
                )
            )

        for kprobe in key_probes:
            tbl = kprobe.table_name.lower()
            if tbl not in cand_tables:
                continue
            total_rows, distinct_keys = _query_key_multiplicity(
                con, cand_tables[tbl], kprobe.key_columns, kprobe.filter_sql
            )
            dup_factor = (total_rows / distinct_keys) if distinct_keys > 0 else 1.0
            key_multiplicities.append(
                KeyMultiplicityDrift(
                    table_name=tbl,
                    key_columns=list(kprobe.key_columns),
                    total_rows=total_rows,
                    distinct_keys=distinct_keys,
                    duplication_factor=dup_factor,
                    has_duplicates=(total_rows > distinct_keys),
                )
            )
    finally:
        con.close()

    has_structural = bool(tables_added or tables_removed or table_diffs)
    has_semantic = bool(
        any(e.values_added or e.values_removed for e in enum_drifts)
        or any(s.negative_regime_emerged for s in sign_drifts)
        or any(k.has_duplicates for k in key_multiplicities)
    )

    return UpstreamDriftReport(
        baseline_dir=str(baseline_dir),
        candidate_dir=str(candidate_dir),
        tables_added=tables_added,
        tables_removed=tables_removed,
        table_diffs=table_diffs,
        enum_drifts=enum_drifts,
        sign_drifts=sign_drifts,
        key_multiplicities=key_multiplicities,
        has_structural_drift=has_structural,
        has_semantic_drift=has_semantic,
    )


def extract_parquet_enum_evidence(
    raw_dir: Path,
    lineage_map: Mapping[str, tuple[str, str]],
) -> dict[str, set[str]]:
    """Extract observed upstream enum values directly from a single read-only Parquet directory."""
    raw_tables = _discover_parquet_tables(raw_dir)
    con = _connect_duckdb_memory()
    cache: dict[tuple[str, str], set[str]] = {}
    evidence: dict[str, set[str]] = {}
    try:
        for target_key, (raw_table, raw_col) in lineage_map.items():
            key = (raw_table.lower(), raw_col.upper())
            if key not in cache:
                parquet_path = raw_tables.get(raw_table.lower())
                if parquet_path is None:
                    continue
                counts = _query_enum_counts(con, parquet_path, raw_col)
                cache[key] = set(counts.keys())
            evidence[target_key] = set(cache[key])
    finally:
        con.close()
    return evidence
