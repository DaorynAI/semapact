"""Optional DuckDB/Parquet read-side platform adapters for SemaPact."""

from semapact.platforms.duckdb.drift import (
    detect_parquet_drift,
    extract_parquet_enum_evidence,
)

__all__ = [
    "detect_parquet_drift",
    "extract_parquet_enum_evidence",
]
