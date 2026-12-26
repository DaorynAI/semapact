"""TDD tests for the delegated datacontract-cli>=1.2.0 DQ check adapter."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
)

from semapact.verification import (
    MIN_DATACONTRACT_CLI_VERSION,
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    CheckTier,
    DataContractDQConfig,
    build_check_result,
    execute_datacontract_dq_check,
    extract_declared_executable_quality_rules,
    verify_datacontract_cli_compatibility,
)


def _contract_with_quality(
    *,
    include_schema_sql: bool = True,
    include_prop_library: bool = True,
    include_text_only: bool = False,
) -> OpenDataContractStandard:
    prop_quality: list[DataQuality] = []
    if include_prop_library:
        prop_quality.append(
            DataQuality(
                id="q-amount-nonneg",
                type="library",
                metric="nullValues",
                mustBe=0,
            )
        )
    if include_text_only:
        prop_quality.append(
            DataQuality(
                id="q-doc-only",
                type="text",
                description="Human-readable business note only.",
            )
        )

    schema_quality: list[DataQuality] = []
    if include_schema_sql:
        schema_quality.append(
            DataQuality(
                id="q-orders-rowcount",
                type="sql",
                query="SELECT COUNT(*) FROM orders",
                mustBeGreaterThan=0,
            )
        )

    return OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders-dp",
        name="Orders",
        version="1.0.0",
        status="active",
        schema=[
            SchemaObject(
                name="orders",
                quality=schema_quality or None,
                properties=[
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
                        quality=prop_quality or None,
                    ),
                ],
            )
        ],
    )


@dataclass
class _FakeCheck:
    name: str
    result: str
    category: str | None = "quality"
    type: str | None = "quality"
    model: str | None = "orders"
    field: str | None = None
    qualityId: str | None = None
    reason: str | None = None
    failedSamples: Any = None


@dataclass
class _FakeRun:
    result: str
    checks: list[Any]
    datacontractCliVersion: str = "1.2.12"
    runId: str = "dc-run-001"
    filters: dict[str, str] | None = None


def test_real_installed_datacontract_cli_meets_minimum_version_contract() -> None:
    assert MIN_DATACONTRACT_CLI_VERSION == (1, 2, 0)
    compat = verify_datacontract_cli_compatibility()
    assert compat.compatible is True
    assert compat.version is not None
    assert compat.reason is None


def test_extract_declared_executable_quality_rules_excludes_text_and_is_deterministic() -> None:
    contract = _contract_with_quality(
        include_schema_sql=True,
        include_prop_library=True,
        include_text_only=True,
    )
    rules = extract_declared_executable_quality_rules(contract)
    assert len(rules) == 2
    assert [(r.schema_name, r.field_name, r.quality_id, r.rule_type) for r in rules] == [
        ("orders", None, "q-orders-rowcount", "sql"),
        ("orders", "amount", "q-amount-nonneg", "library"),
    ]


def test_version_and_signature_incompatibility_fails_closed() -> None:
    contract = _contract_with_quality()

    # Older datacontract-cli version (<1.2.0) fails closed
    old_ver = execute_datacontract_dq_check(
        contract,
        version_getter=lambda: "0.12.4",
    )
    assert old_ver.outcome is CheckOutcome.INDETERMINATE
    assert old_ver.failure_class is CheckFailureClass.ENVIRONMENT_PRECONDITION
    assert "DATACONTRACT_CLI_VERSION_UNSUPPORTED" in old_ver.reason_codes

    # Unparseable/missing version fails closed
    bad_ver = execute_datacontract_dq_check(
        contract,
        version_getter=lambda: "invalid-ver",
    )
    assert bad_ver.outcome is CheckOutcome.INDETERMINATE
    assert bad_ver.failure_class is CheckFailureClass.ENVIRONMENT_PRECONDITION

    # Upstream DataContract.__init__ missing include_failed_samples fails closed
    class _LegacyDataContract:
        def __init__(self, data_contract: Any = None, check_categories: Any = None) -> None:
            self._dc = data_contract

        def test(self) -> Any:
            raise AssertionError("must not execute incompatible runner")

    sig_fail = execute_datacontract_dq_check(
        contract,
        version_getter=lambda: "1.2.12",
        datacontract_cls=_LegacyDataContract,
    )
    assert sig_fail.outcome is CheckOutcome.INDETERMINATE
    assert sig_fail.failure_class is CheckFailureClass.ENVIRONMENT_PRECONDITION
    assert "DATACONTRACT_CLI_API_INCOMPATIBLE" in sig_fail.reason_codes


def test_delegated_dq_binds_quality_only_no_samples_filters_and_redacts_stdio() -> None:
    contract = _contract_with_quality()
    captured_kwargs: dict[str, Any] = {}

    class _RecordingDataContract:
        def __init__(
            self,
            *,
            data_contract: Any = None,
            server: str | None = None,
            schema_name: str = "all",
            check_categories: set[str] | None = None,
            include_failed_samples: bool = False,
            filters: dict[str, str] | None = None,
            filter: str | None = None,
            quality_ids: set[str] | None = None,
        ) -> None:
            captured_kwargs.update(
                {
                    "data_contract": data_contract,
                    "server": server,
                    "schema_name": schema_name,
                    "check_categories": check_categories,
                    "include_failed_samples": include_failed_samples,
                    "filters": filters,
                    "filter": filter,
                    "quality_ids": quality_ids,
                }
            )

        def test(self) -> _FakeRun:
            print("Connecting with Bearer tok_secret_stdout_999")
            import sys

            print("stderr leak dapi998877665544", file=sys.stderr)
            return _FakeRun(
                result="passed",
                filters={"orders": "order_date >= '2026-01-01'"},
                checks=[
                    _FakeCheck(
                        name="rowcount",
                        result="passed",
                        qualityId="q-orders-rowcount",
                        failedSamples=[{"email": "secret@example.com"}],
                    ),
                    _FakeCheck(
                        name="nullValues",
                        result="passed",
                        field="amount",
                        qualityId="q-amount-nonneg",
                        failedSamples=[{"ssn": "123-45-6789"}],
                    ),
                ],
            )

    config = DataContractDQConfig(
        server="production",
        filters={"orders": "order_date >= '2026-01-01'"},
        data_slice="2026-01-01..2026-01-07",
    )
    before_contract = copy.deepcopy(contract)

    raw = execute_datacontract_dq_check(
        contract,
        config=config,
        version_getter=lambda: "1.2.12",
        datacontract_cls=_RecordingDataContract,
    )

    assert contract == before_contract
    assert captured_kwargs["check_categories"] == {"quality"}
    assert captured_kwargs["include_failed_samples"] is False
    assert captured_kwargs["server"] == "production"
    assert captured_kwargs["filters"] == {"orders": "order_date >= '2026-01-01'"}
    assert raw.outcome is CheckOutcome.PASS
    assert raw.failure_class is CheckFailureClass.NONE
    assert raw.evidence["declared_rule_count"] == 2
    assert raw.evidence["executed_check_count"] == 2
    assert raw.evidence["data_slice"] == "2026-01-01..2026-01-07"

    # Verify full CheckResult serialization leaks zero secrets or failedSamples
    result = build_check_result(
        check_id="dq.datacontract",
        tier=CheckTier.L2_CLOUD_RUNTIME,
        outcome=raw.outcome,
        failure_class=raw.failure_class,
        input_bindings=CheckInputBinding(
            contract_id="orders-dp",
            candidate_revision_ref="git:cand",
            data_slice="2026-01-01..2026-01-07",
            tool_version="datacontract-cli==1.2.12",
        ),
        summary=raw.summary,
        pointers=raw.pointers,
        reason_codes=raw.reason_codes,
        evidence=raw.evidence,
        recorded_at=datetime(2026, 12, 24, 5, 0, tzinfo=UTC),
        duration_ms=25,
    )
    serialized = json.dumps(result.model_dump(mode="json"))
    for forbidden in (
        "tok_secret_stdout_999",
        "dapi998877665544",
        "secret@example.com",
        "123-45-6789",
    ):
        assert forbidden not in serialized


def test_declared_vs_executed_alignment_fails_closed_on_silent_skip_or_empty() -> None:
    contract = _contract_with_quality()

    class _PartialSkipDataContract:
        def __init__(
            self,
            *,
            data_contract: Any = None,
            server: str | None = None,
            schema_name: str = "all",
            check_categories: set[str] | None = None,
            include_failed_samples: bool = False,
            filters: dict[str, str] | None = None,
            filter: str | None = None,
            quality_ids: set[str] | None = None,
        ) -> None:
            pass

        def test(self) -> _FakeRun:
            # Silently skipped q-amount-nonneg and still reported run.result="passed"
            return _FakeRun(
                result="passed",
                checks=[
                    _FakeCheck(
                        name="rowcount",
                        result="passed",
                        qualityId="q-orders-rowcount",
                    )
                ],
            )

    skipped = execute_datacontract_dq_check(
        contract,
        version_getter=lambda: "1.2.12",
        datacontract_cls=_PartialSkipDataContract,
    )
    assert skipped.outcome is CheckOutcome.INDETERMINATE
    assert skipped.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
    assert "DQ_DECLARED_EXECUTED_MISMATCH" in skipped.reason_codes
    assert any(p.rule_id == "q-amount-nonneg" for p in skipped.pointers)

    # Empty executed check set must NEVER pass
    class _EmptyRunDataContract(_PartialSkipDataContract):
        def test(self) -> _FakeRun:
            return _FakeRun(result="passed", checks=[])

    empty_run = execute_datacontract_dq_check(
        contract,
        version_getter=lambda: "1.2.12",
        datacontract_cls=_EmptyRunDataContract,
    )
    assert empty_run.outcome is CheckOutcome.INDETERMINATE
    assert empty_run.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
    assert "DQ_DECLARED_EXECUTED_MISMATCH" in empty_run.reason_codes

    # Contract with zero executable quality rules (text-only) must fail closed, never PASS
    text_only_contract = _contract_with_quality(
        include_schema_sql=False,
        include_prop_library=False,
        include_text_only=True,
    )
    no_rules = execute_datacontract_dq_check(
        text_only_contract,
        version_getter=lambda: "1.2.12",
        datacontract_cls=_EmptyRunDataContract,
    )
    assert no_rules.outcome is CheckOutcome.INDETERMINATE
    assert no_rules.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
    assert "NO_DECLARED_EXECUTABLE_QUALITY_RULES" in no_rules.reason_codes


def test_malformed_output_and_failing_dq_checks_are_handled_fail_closed() -> None:
    contract = _contract_with_quality()

    class _MalformedDataContract:
        def __init__(
            self,
            *,
            data_contract: Any = None,
            server: str | None = None,
            schema_name: str = "all",
            check_categories: set[str] | None = None,
            include_failed_samples: bool = False,
            filters: dict[str, str] | None = None,
            filter: str | None = None,
            quality_ids: set[str] | None = None,
        ) -> None:
            pass

        def test(self) -> Any:
            return {"unexpected": "shape"}

    malformed = execute_datacontract_dq_check(
        contract,
        version_getter=lambda: "1.2.12",
        datacontract_cls=_MalformedDataContract,
    )
    assert malformed.outcome is CheckOutcome.INDETERMINATE
    assert malformed.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
    assert "DATACONTRACT_CLI_MALFORMED_OUTPUT" in malformed.reason_codes

    class _FailingDQDataContract(_MalformedDataContract):
        def test(self) -> _FakeRun:
            return _FakeRun(
                result="failed",
                checks=[
                    _FakeCheck(
                        name="rowcount",
                        result="passed",
                        qualityId="q-orders-rowcount",
                    ),
                    _FakeCheck(
                        name="nullValues",
                        result="failed",
                        field="amount",
                        qualityId="q-amount-nonneg",
                        reason="Found 3 null values with token=dapi_secret_9999",
                        failedSamples=[{"order_id": "sensitive-1"}],
                    ),
                ],
            )

    failed = execute_datacontract_dq_check(
        contract,
        version_getter=lambda: "1.2.12",
        datacontract_cls=_FailingDQDataContract,
    )
    assert failed.outcome is CheckOutcome.FAIL
    assert failed.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
    assert len(failed.pointers) == 1
    assert failed.pointers[0].rule_id == "q-amount-nonneg"
    assert "dapi_secret_9999" not in failed.pointers[0].hint


def test_dq_warning_result_preserves_warning_pointers_and_evidence() -> None:
    contract = _contract_with_quality()

    class _WarningDQDataContract:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def test(self) -> _FakeRun:
            return _FakeRun(
                result="warning",
                checks=[
                    _FakeCheck(
                        name="rowcount",
                        result="passed",
                        qualityId="q-orders-rowcount",
                    ),
                    _FakeCheck(
                        name="nullValues",
                        result="warning",
                        field="amount",
                        qualityId="q-amount-nonneg",
                        reason="Soft warning threshold exceeded",
                    ),
                ],
            )

    warned = execute_datacontract_dq_check(
        contract,
        version_getter=lambda: "1.2.12",
        datacontract_cls=_WarningDQDataContract,
    )
    assert warned.outcome is CheckOutcome.PASS
    assert warned.failure_class is CheckFailureClass.NONE
    assert warned.evidence["warning_count"] == 1
    assert len(warned.pointers) == 1
    assert warned.pointers[0].rule_id == "q-amount-nonneg"
    assert "warning" in warned.summary.lower()
    # PII minimization: PASS evidence omits raw captured stdout/stderr text
    assert "captured_stdout" not in warned.evidence
    assert "captured_stderr" not in warned.evidence
    assert warned.evidence["captured_stdout_chars"] == 0
    assert warned.evidence["captured_stderr_chars"] == 0


def test_dq_unknown_or_info_check_result_fails_closed_as_indeterminate() -> None:
    """P0 security: run.result=='passed' with an 'unknown' or 'info' quality check must NEVER emit PASS."""
    contract = _contract_with_quality()

    for bad_status in ("unknown", "info"):
        class _IndeterminateCheckDQ:
            _status = bad_status

            def __init__(self, **_kwargs: Any) -> None:
                pass

            def test(self) -> _FakeRun:
                return _FakeRun(
                    result="passed",
                    checks=[
                        _FakeCheck(
                            name="rowcount",
                            result="passed",
                            qualityId="q-orders-rowcount",
                        ),
                        _FakeCheck(
                            name="nullValues",
                            result=self._status,
                            field="amount",
                            qualityId="q-amount-nonneg",
                            reason=f"Check ended as {self._status}",
                        ),
                    ],
                )

        outcome = execute_datacontract_dq_check(
            contract,
            version_getter=lambda: "1.2.12",
            datacontract_cls=_IndeterminateCheckDQ,
        )
        assert outcome.outcome is CheckOutcome.INDETERMINATE
        assert outcome.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
        assert any(p.rule_id == "q-amount-nonneg" for p in outcome.pointers)


def test_dq_quality_ids_validates_signature_and_fails_closed_on_missing_requested_id() -> None:
    """P1: quality_ids must verify DataContract.__init__ signature and reject any missing requested ID."""
    contract = _contract_with_quality()

    # 1. Missing quality_ids param on DataContract.__init__ fails closed
    class _NoQualityIdsDataContract:
        def __init__(
            self,
            *,
            data_contract: Any = None,
            check_categories: set[str] | None = None,
            include_failed_samples: bool = False,
        ) -> None:
            pass

        def test(self) -> Any:
            raise AssertionError("must not execute when quality_ids kwarg is unsupported")

    sig_res = execute_datacontract_dq_check(
        contract,
        config=DataContractDQConfig(quality_ids=("q-orders-rowcount",)),
        version_getter=lambda: "1.2.12",
        datacontract_cls=_NoQualityIdsDataContract,
    )
    assert sig_res.outcome is CheckOutcome.INDETERMINATE
    assert sig_res.failure_class is CheckFailureClass.ENVIRONMENT_PRECONDITION
    assert "DATACONTRACT_CLI_API_INCOMPATIBLE" in sig_res.reason_codes

    # 2. Requesting one existing ID + one nonexistent ID must fail closed, never PASS on q1 alone
    class _NeverRunDQ:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def test(self) -> Any:
            raise AssertionError("must fail closed before execution when a requested quality_id is missing")

    missing_res = execute_datacontract_dq_check(
        contract,
        config=DataContractDQConfig(
            quality_ids=("q-orders-rowcount", "q-does-not-exist"),
        ),
        version_getter=lambda: "1.2.12",
        datacontract_cls=_NeverRunDQ,
    )
    assert missing_res.outcome is CheckOutcome.INDETERMINATE
    assert missing_res.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
    assert "REQUESTED_QUALITY_ID_NOT_FOUND" in missing_res.reason_codes
    assert any(p.rule_id == "q-does-not-exist" for p in missing_res.pointers)


def test_dq_run_identity_mismatch_fails_closed() -> None:
    """Upstream Run returning mismatched dataContractId, dataContractVersion, or server must fail closed."""
    contract = _contract_with_quality()  # id="orders-dp", version="1.0.0"

    @dataclass
    class _IdentityRun(_FakeRun):
        dataContractId: str | None = None
        dataContractVersion: str | None = None
        server: str | None = None

    def _passing_checks() -> list[_FakeCheck]:
        return [
            _FakeCheck(name="rowcount", result="passed", qualityId="q-orders-rowcount"),
            _FakeCheck(
                name="nullValues",
                result="passed",
                field="amount",
                qualityId="q-amount-nonneg",
            ),
        ]

    # 1. Exact matching identity -> PASS
    class _MatchingIdentityDQ:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def test(self) -> _IdentityRun:
            return _IdentityRun(
                result="passed",
                checks=_passing_checks(),
                dataContractId="orders-dp",
                dataContractVersion="1.0.0",
                server="production",
            )

    matched = execute_datacontract_dq_check(
        contract,
        config=DataContractDQConfig(server="production"),
        version_getter=lambda: "1.2.12",
        datacontract_cls=_MatchingIdentityDQ,
    )
    assert matched.outcome is CheckOutcome.PASS
    assert matched.evidence["run_contract_id"] == "orders-dp"
    assert matched.evidence["run_contract_version"] == "1.0.0"
    assert matched.evidence["run_server"] == "production"

    # 2. When cfg.server is None, non-empty run.server is accepted (default server)
    default_srv = execute_datacontract_dq_check(
        contract,
        config=DataContractDQConfig(server=None),
        version_getter=lambda: "1.2.12",
        datacontract_cls=_MatchingIdentityDQ,
    )
    assert default_srv.outcome is CheckOutcome.PASS

    # 3. Any non-empty identity mismatch -> fail-closed BLOCK with DATACONTRACT_RUN_IDENTITY_MISMATCH
    for run_id_val, run_ver_val, run_srv_val, expected_loc in (
        ("payments-dp", "1.0.0", "production", "run.dataContractId"),
        ("orders-dp", "9.9.9", "production", "run.dataContractVersion"),
        ("orders-dp", "1.0.0", "staging", "run.server"),
    ):
        class _TamperedIdentityDQ:
            _cid = run_id_val
            _ver = run_ver_val
            _srv = run_srv_val

            def __init__(self, **_kwargs: Any) -> None:
                pass

            def test(self) -> _IdentityRun:
                return _IdentityRun(
                    result="passed",
                    checks=_passing_checks(),
                    dataContractId=self._cid,
                    dataContractVersion=self._ver,
                    server=self._srv,
                )

        res = execute_datacontract_dq_check(
            contract,
            config=DataContractDQConfig(server="production"),
            version_getter=lambda: "1.2.12",
            datacontract_cls=_TamperedIdentityDQ,
        )
        assert res.outcome is CheckOutcome.BLOCK
        assert res.failure_class is CheckFailureClass.DATA_QUALITY_FAILURE
        assert "DATACONTRACT_RUN_IDENTITY_MISMATCH" in res.reason_codes
        assert any(
            p.location == expected_loc and p.rule_id == "DATACONTRACT_RUN_IDENTITY_MISMATCH"
            for p in res.pointers
        )
