"""Lazy read-only DuckDB adapter for Public Control-Totals reconciliation."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

from semapact.exceptions import ValidationError
from semapact.verification.control_totals import assert_readonly_select_sql
from semapact.verification.source_recon import SQLControlTotalsReaderBase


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


class DuckDBControlTotalsReader(SQLControlTotalsReaderBase):
    """Read-only scalar aggregate reader backed by DuckDB (file read_only=True or connection)."""

    driver_name: str = "duckdb"
    quote_char: Literal['"', "`"] = '"'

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
        self._batch_connection: Any | None = None

    @contextlib.contextmanager
    def batch_session(self) -> Iterator[None]:
        """Hold one read_only=True DuckDB connection across a batch for snapshot atomicity."""
        if self._connection is not None or self._batch_connection is not None:
            yield
            return
        if self._duckdb_path is None:
            raise ValidationError(
                "DuckDBControlTotalsReader has no connection or duckdb_path"
            )
        con = _open_readonly_duckdb(self._duckdb_path)
        self._batch_connection = con
        try:
            yield
        finally:
            self._batch_connection = None
            con.close()

    def execute_readonly_scalar(self, sql: str) -> float | None:
        """Execute one validated read-only SELECT statement and return its single scalar value."""
        safe_sql = assert_readonly_select_sql(sql)
        owned_con: Any | None = None
        con = self._connection if self._connection is not None else self._batch_connection
        try:
            if con is None:
                if self._duckdb_path is None:
                    raise ValidationError(
                        "DuckDBControlTotalsReader has no connection or duckdb_path"
                    )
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
        return float(raw_val)
