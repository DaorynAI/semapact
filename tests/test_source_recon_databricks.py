"""Mock unit tests for lazy read-only DatabricksControlTotalsReader."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from semapact.exceptions import ValidationError
from semapact.platforms.databricks.control_totals import DatabricksControlTotalsReader
from semapact.verification import (
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    ComparisonMode,
    ConservationTerm,
    ControlTotalExpectation,
    ControlTotalMetricType,
    ControlTotalsContract,
    ReferenceSourceSpec,
    evaluate_control_totals,
)


@dataclass
class _StubError:
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass
class _StubStatus:
    state: str
    error: Any = None


@dataclass
class _StubResult:
    data_array: list[list[Any]] | None


@dataclass
class _StubResponse:
    statement_id: str
    status: _StubStatus
    result: _StubResult | None = None


class _MockStatementExecutionAPI:
    def __init__(self, responses: list[_StubResponse]) -> None:
        self._responses = list(responses)
        self.executed_statements: list[tuple[str, str]] = []
        self.polled_ids: list[str] = []
        self.cancelled_ids: list[str] = []

    def execute_statement(
        self,
        *,
        statement: str,
        warehouse_id: str,
        wait_timeout: str = "10s",
    ) -> _StubResponse:
        self.executed_statements.append((statement, warehouse_id))
        return self._responses.pop(0)

    def get_statement(self, statement_id: str) -> _StubResponse:
        self.polled_ids.append(statement_id)
        return self._responses.pop(0)

    def cancel_statement(self, statement_id: str) -> None:
        self.cancelled_ids.append(statement_id)


class _MockWorkspaceClient:
    def __init__(self, responses: list[_StubResponse]) -> None:
        self.statement_execution = _MockStatementExecutionAPI(responses)


def test_databricks_reader_polls_and_parses_scalar_aggregates_readonly() -> None:
    client = _MockWorkspaceClient(
        [
            # First query polls once before SUCCEEDED
            _StubResponse("stmt-1", _StubStatus("PENDING")),
            _StubResponse("stmt-1", _StubStatus("SUCCEEDED"), _StubResult([["42"]])),
            # Second query returns immediately
            _StubResponse("stmt-2", _StubStatus("SUCCEEDED"), _StubResult([["42.0"]])),
            # Third query: orphan key count = 0
            _StubResponse("stmt-3", _StubStatus("SUCCEEDED"), _StubResult([["0"]])),
            # Fourth query: conservation sum = 0.0
            _StubResponse("stmt-4", _StubStatus("SUCCEEDED"), _StubResult([["0.0"]])),
        ]
    )
    reader = DatabricksControlTotalsReader(
        client=client,
        warehouse_id="wh-readonly-01",
        poll_interval_seconds=0.0,
    )
    contract = ControlTotalsContract(
        contract_id="sales-dp",
        target_asset="prod.silver.orders",
        data_slice="2026-12-20",
        slice_predicate="order_date = '2026-12-20'",
        expectations=(
            ControlTotalExpectation(
                expectation_id="row_count",
                metric_type=ControlTotalMetricType.ROW_COUNT,
                comparison=ComparisonMode.EXACT,
                reference_source=ReferenceSourceSpec(
                    asset="prod.bronze.orders",
                    slice_predicate="order_date = '2026-12-20'",
                ),
            ),
            ControlTotalExpectation(
                expectation_id="orphan_customers",
                metric_type=ControlTotalMetricType.ORPHAN_KEY_COUNT,
                key_columns=("customer_id",),
                reference_asset="prod.silver.customers",
                reference_key_columns=("customer_id",),
                comparison=ComparisonMode.MAX_THRESHOLD,
                expected_value=0.0,
            ),
            ControlTotalExpectation(
                expectation_id="conservation_net",
                metric_type=ControlTotalMetricType.CONSERVATION_SUM,
                terms=(
                    ConservationTerm(column="gross_amount", coefficient=1.0),
                    ConservationTerm(column="discount_amount", coefficient=-1.0),
                    ConservationTerm(column="net_amount", coefficient=-1.0),
                ),
                comparison=ComparisonMode.ABS_TOL,
                abs_tol=1e-4,
                expected_value=0.0,
            ),
        ),
    )

    raw = evaluate_control_totals(
        control_totals=contract,
        input_bindings=CheckInputBinding(
            contract_id="sales-dp",
            candidate_revision_ref="git:cand-1",
            data_slice="2026-12-20",
        ),
        reader=reader,
    )
    assert raw.outcome is CheckOutcome.PASS
    assert client.statement_execution.polled_ids == ["stmt-1"]
    assert len(client.statement_execution.executed_statements) == 4
    for stmt, wh_id in client.statement_execution.executed_statements:
        assert wh_id == "wh-readonly-01"
        assert stmt.lstrip().upper().startswith("SELECT")
        assert "`prod`" in stmt


def test_databricks_reader_readonly_guard_blocks_non_select_before_client_call() -> None:
    client = _MockWorkspaceClient([])
    reader = DatabricksControlTotalsReader(
        client=client,
        warehouse_id="wh-readonly-01",
        poll_interval_seconds=0.0,
    )
    for forbidden_sql in (
        "DROP TABLE prod.silver.orders",
        "DELETE FROM prod.silver.orders",
        "UPDATE prod.silver.orders SET x = 1",
        "INSERT INTO prod.silver.orders VALUES (1)",
        "SELECT 1; DROP TABLE prod.silver.orders",
    ):
        with pytest.raises(ValidationError):
            reader.execute_readonly_scalar(forbidden_sql)

    assert client.statement_execution.executed_statements == []


def test_databricks_reader_rejects_multi_row_response_and_redacts_secrets_in_errors() -> None:
    # 1. Multi-row response rejected fail-closed (never return raw business rows)
    multi_row_client = _MockWorkspaceClient(
        [
            _StubResponse(
                "stmt-multi",
                _StubStatus("SUCCEEDED"),
                _StubResult([["10"], ["20"]]),
            )
        ]
    )
    multi_reader = DatabricksControlTotalsReader(
        client=multi_row_client,
        warehouse_id="wh-01",
        poll_interval_seconds=0.0,
    )
    with pytest.raises(RuntimeError, match="single scalar"):
        multi_reader.execute_readonly_scalar("SELECT COUNT(*) FROM prod.silver.orders")

    # 2. Failed Databricks statement redacts credentials/tokens
    failed_client = _MockWorkspaceClient(
        [
            _StubResponse(
                "stmt-err",
                _StubStatus(
                    "FAILED",
                    error=_StubError(
                        "Auth failed with Bearer secret_token_abc123 and dapi999988887777"
                    ),
                ),
            )
        ]
    )
    failed_reader = DatabricksControlTotalsReader(
        client=failed_client,
        warehouse_id="wh-01",
        poll_interval_seconds=0.0,
    )
    contract = ControlTotalsContract(
        contract_id="sales-dp",
        target_asset="prod.silver.orders",
        data_slice="2026-12-20",
        expectations=(
            ControlTotalExpectation(
                expectation_id="row_count",
                metric_type=ControlTotalMetricType.ROW_COUNT,
                comparison=ComparisonMode.EXACT,
                expected_value=10.0,
            ),
        ),
    )
    raw = evaluate_control_totals(
        control_totals=contract,
        input_bindings=CheckInputBinding(
            contract_id="sales-dp",
            candidate_revision_ref="git:cand-1",
            data_slice="2026-12-20",
        ),
        reader=failed_reader,
    )
    assert raw.outcome is CheckOutcome.INDETERMINATE
    assert raw.failure_class is CheckFailureClass.EXECUTION_ERROR
    assert "secret_token_abc123" not in raw.summary
    assert "dapi999988887777" not in raw.summary


def test_databricks_reader_timeout_attempts_best_effort_cancel_statement() -> None:
    client = _MockWorkspaceClient(
        [
            _StubResponse("stmt-slow", _StubStatus("PENDING")),
            _StubResponse("stmt-slow", _StubStatus("RUNNING")),
            _StubResponse("stmt-slow", _StubStatus("RUNNING")),
        ]
    )
    reader = DatabricksControlTotalsReader(
        client=client,
        warehouse_id="wh-01",
        poll_interval_seconds=0.0,
        max_poll_attempts=2,
    )
    with pytest.raises(RuntimeError, match="did not reach terminal state"):
        reader.execute_readonly_scalar("SELECT COUNT(*) FROM prod.silver.orders")

    assert client.statement_execution.cancelled_ids == ["stmt-slow"]
