"""Lazy read-only Databricks SQL Warehouse adapter for Public Control-Totals reconciliation."""

from __future__ import annotations

import contextlib
import time
from typing import Any, Literal

from semapact.exceptions import ValidationError
from semapact.platforms.databricks.client import create_databricks_workspace_client
from semapact.verification.control_totals import assert_readonly_select_sql
from semapact.verification.redaction import redact_text
from semapact.verification.source_recon import SQLControlTotalsReaderBase

_TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELED", "CLOSED"})


class DatabricksControlTotalsReader(SQLControlTotalsReaderBase):
    """Read-only scalar aggregate reader backed by Databricks Statement Execution API."""

    driver_name: str = "databricks"
    quote_char: Literal['"', "`"] = "`"

    def __init__(
        self,
        *,
        warehouse_id: str,
        client: Any | None = None,
        workspace_url: str | None = None,
        token: str | None = None,
        profile: str | None = None,
        poll_interval_seconds: float = 0.5,
        max_poll_attempts: int = 120,
    ) -> None:
        cleaned_wh = warehouse_id.strip() if isinstance(warehouse_id, str) else ""
        if not cleaned_wh:
            raise ValidationError(
                "DatabricksControlTotalsReader requires a non-empty warehouse_id"
            )
        if poll_interval_seconds < 0:
            raise ValueError("poll_interval_seconds must be non-negative")
        if max_poll_attempts < 1:
            raise ValueError("max_poll_attempts must be positive")

        self._warehouse_id = cleaned_wh
        self._client = client
        self._workspace_url = workspace_url
        self._token = token
        self._profile = profile
        self._poll_interval_seconds = poll_interval_seconds
        self._max_poll_attempts = max_poll_attempts

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = create_databricks_workspace_client(
                workspace_url=self._workspace_url,
                token=self._token,
                profile=self._profile,
            )
        return self._client

    def execute_readonly_scalar(self, sql: str) -> float | None:
        """Execute one validated read-only SELECT statement on Databricks SQL Warehouse."""
        safe_sql = assert_readonly_select_sql(sql)
        client = self._get_client()

        response = client.statement_execution.execute_statement(
            statement=safe_sql,
            warehouse_id=self._warehouse_id,
            wait_timeout="10s",
        )
        state = _statement_state(response)
        attempts = 0
        while state not in _TERMINAL_STATES:
            statement_id = getattr(response, "statement_id", None)
            if not statement_id:
                raise RuntimeError(
                    "Databricks statement is non-terminal but returned no statement_id"
                )
            if attempts >= self._max_poll_attempts:
                cancel_fn = getattr(client.statement_execution, "cancel_statement", None)
                if callable(cancel_fn):
                    with contextlib.suppress(Exception):
                        cancel_fn(statement_id)
                raise RuntimeError(
                    f"Databricks statement did not reach terminal state: {statement_id}"
                )
            if self._poll_interval_seconds:
                time.sleep(self._poll_interval_seconds)
            response = client.statement_execution.get_statement(statement_id)
            state = _statement_state(response)
            attempts += 1

        if state != "SUCCEEDED":
            status = getattr(response, "status", None)
            error = getattr(status, "error", None)
            safe_error = redact_text(str(error or "unknown error"), max_chars=256)
            raise RuntimeError(
                f"Databricks read-only control-totals statement finished with state {state}: {safe_error}"
            )

        result = getattr(response, "result", None)
        data_array = getattr(result, "data_array", None) if result is not None else None
        if not data_array:
            return None
        if len(data_array) != 1 or len(data_array[0]) != 1:
            raise RuntimeError(
                "Databricks read-only control-totals query must return a single scalar row and column"
            )
        raw_val = data_array[0][0]
        if raw_val is None:
            return None
        return float(raw_val)


def _statement_state(response: Any) -> str:
    status = getattr(response, "status", None)
    state = getattr(status, "state", None)
    if state is None:
        raise RuntimeError(
            "Databricks statement response did not contain status.state"
        )
    value = getattr(state, "value", state)
    return str(value).upper()
