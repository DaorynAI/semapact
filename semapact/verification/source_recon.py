"""Pure domain read-only source-recon control-totals evaluation engine.

Decoupled from all runtime/database drivers via ``ControlTotalsMetricReader`` and
``SQLControlTotalsReaderBase``. Enforces:
- Cross-contract, cross-slice, and signed-snapshot anti-replay binding checks.
- Fail-closed mandatory policy (unsupported driver/metric -> BLOCK + UNSUPPORTED_MANDATORY_CHECK).
- Aggregate-only scalar evidence routed through ``semapact.verification.redaction`` (zero raw rows).
- Deterministic FeedbackPointers for external agent repair and stable SHA-256 fingerprints.
"""

from __future__ import annotations

import contextlib
import hashlib
import math
from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field, field_validator

from semapact.exceptions import ValidationError
from semapact.utils.deterministic import canonical_compact_json
from semapact.verification.control_totals import (
    ComparisonMode,
    ControlTotalExpectation,
    ControlTotalMetricType,
    ControlTotalsContract,
    ControlTotalSnapshot,
    build_control_total_select_sql,
)
from semapact.verification.models import (
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    FeedbackPointer,
    VerificationModel,
)
from semapact.verification.redaction import redact_payload, redact_text
from semapact.verification.registry import RawCheckOutcome


class UnsupportedMetricError(Exception):
    """Raised by a ControlTotalsMetricReader when a metric primitive is not supported."""


class MetricObservation(VerificationModel):
    """Scalar aggregate observation returned by a read-only metric reader (never raw rows)."""

    value: float | None
    observation_fingerprint: str
    driver_name: str
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("observation_fingerprint", "driver_name")
    @classmethod
    def _require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("MetricObservation fingerprint and driver_name must not be empty")
        return cleaned

    @field_validator("metadata")
    @classmethod
    def _normalize_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return redact_payload(value)


@runtime_checkable
class ControlTotalsMetricReader(Protocol):
    """Read-only scalar aggregate reader seam implemented by DuckDB / Databricks adapters."""

    driver_name: str
    supported_metrics: frozenset[ControlTotalMetricType]

    def read_target_metric(
        self,
        contract: ControlTotalsContract,
        expectation: ControlTotalExpectation,
    ) -> MetricObservation:
        """Read one scalar aggregate metric from the target table/view."""
        ...

    def read_reference_metric(
        self,
        contract: ControlTotalsContract,
        expectation: ControlTotalExpectation,
    ) -> MetricObservation:
        """Read one scalar aggregate metric from a same-workspace read-only reference table/view."""
        ...


class SQLControlTotalsReaderBase(ABC):
    """Shared SQL query-building and observation-fingerprinting base for SQL metric readers.

    Eliminates duplicate SQL generation and fingerprint logic across DuckDB and Databricks
    adapters while keeping driver execution strictly isolated in subclasses.
    """

    driver_name: str
    quote_char: Literal['"', "`"]
    supported_metrics: frozenset[ControlTotalMetricType] = frozenset(
        ControlTotalMetricType
    )

    @contextlib.contextmanager
    def batch_session(self) -> Iterator[None]:
        """Optional per-evaluation session hook for single-snapshot connection reuse."""
        yield

    @abstractmethod
    def execute_readonly_scalar(self, sql: str) -> float | None:
        """Execute one validated read-only SELECT statement and return a single scalar value."""

    def read_target_metric(
        self,
        contract: ControlTotalsContract,
        expectation: ControlTotalExpectation,
    ) -> MetricObservation:
        sql = build_control_total_select_sql(
            contract,
            expectation,
            quote_char=self.quote_char,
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
            quote_char=self.quote_char,
            for_reference=True,
        )
        metric_type = expectation.reference_source.metric_type or expectation.metric_type
        return self._execute_metric(
            sql=sql,
            asset=expectation.reference_source.asset,
            metric_type=metric_type,
            query_role="reference",
        )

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


def evaluate_control_totals(
    *,
    control_totals: ControlTotalsContract | None,
    input_bindings: CheckInputBinding,
    reader: ControlTotalsMetricReader | None,
    snapshot: ControlTotalSnapshot | None = None,
    mandatory: bool = False,
) -> RawCheckOutcome:
    """Evaluate a Public Control-Totals contract against a read-only metric reader."""
    if control_totals is None:
        return _missing_contract_outcome(mandatory=mandatory)

    base_evidence: dict[str, Any] = {
        "contract_id": control_totals.contract_id,
        "contract_digest": control_totals.contract_digest(),
        "target_asset": control_totals.target_asset,
        "data_slice": control_totals.data_slice,
        "mandatory": mandatory,
        "driver_name": reader.driver_name if reader is not None else None,
        "snapshot_digest": snapshot.snapshot_digest if snapshot is not None else None,
        "expectation_count": len(control_totals.expectations),
    }

    binding_failure = _validate_bindings(
        control_totals=control_totals,
        input_bindings=input_bindings,
        snapshot=snapshot,
        base_evidence=base_evidence,
    )
    if binding_failure is not None:
        return binding_failure

    driver_failure = _validate_driver_support(
        control_totals=control_totals,
        reader=reader,
        mandatory=mandatory,
        base_evidence=base_evidence,
    )
    if driver_failure is not None:
        return driver_failure

    if reader is None:  # pragma: no cover - guarded by _validate_driver_support
        return _missing_contract_outcome(mandatory=mandatory)

    expectation_records: list[dict[str, Any]] = []
    failure_pointers: list[FeedbackPointer] = []
    reason_codes: set[str] = set()
    passed_count = 0

    batch_cm = (
        reader.batch_session()
        if isinstance(reader, SQLControlTotalsReaderBase)
        else contextlib.nullcontext()
    )
    with batch_cm:
        for exp in control_totals.expectations:
            outcome_or_tuple = _evaluate_expectation(
                control_totals=control_totals,
                exp=exp,
                reader=reader,
                snapshot=snapshot,
                mandatory=mandatory,
                base_evidence=base_evidence,
            )
            if isinstance(outcome_or_tuple, RawCheckOutcome):
                return outcome_or_tuple

            record, pointer, exp_reasons, passed = outcome_or_tuple
            expectation_records.append(record)
            if passed:
                passed_count += 1
            else:
                reason_codes.update(exp_reasons)
                if pointer is not None:
                    failure_pointers.append(pointer)

    failed_count = len(control_totals.expectations) - passed_count
    evidence: dict[str, Any] = {
        **base_evidence,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "expectations": expectation_records,
    }

    if failed_count > 0:
        return RawCheckOutcome(
            outcome=CheckOutcome.FAIL,
            failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
            summary=(
                f"Control-totals reconciliation failed on {failed_count} of "
                f"{len(control_totals.expectations)} expectation(s) for slice '{control_totals.data_slice}'."
            ),
            pointers=tuple(failure_pointers),
            reason_codes=tuple(sorted(reason_codes)),
            evidence=evidence,
        )

    return RawCheckOutcome(
        outcome=CheckOutcome.PASS,
        failure_class=CheckFailureClass.NONE,
        summary=(
            f"All {passed_count} control-total expectation(s) passed on "
            f"'{control_totals.target_asset}' (slice '{control_totals.data_slice}')."
        ),
        evidence=evidence,
    )


def _missing_contract_outcome(*, mandatory: bool) -> RawCheckOutcome:
    if mandatory:
        return RawCheckOutcome(
            outcome=CheckOutcome.BLOCK,
            failure_class=CheckFailureClass.ENVIRONMENT_PRECONDITION,
            summary="Mandatory source.recon check is missing its Public Control-Totals contract.",
            pointers=(
                FeedbackPointer(
                    location="source.recon",
                    rule_id="CONTROL_TOTALS_CONTRACT_MISSING",
                    hint="Supply a trusted --control-totals contract for mandatory source.recon.",
                ),
            ),
            reason_codes=("CONTROL_TOTALS_CONTRACT_MISSING",),
            evidence={"mandatory": True},
        )
    return RawCheckOutcome(
        outcome=CheckOutcome.INDETERMINATE,
        failure_class=CheckFailureClass.ENVIRONMENT_PRECONDITION,
        summary="No Public Control-Totals contract configured for source.recon; refusing silent PASS.",
        reason_codes=("CONTROL_TOTALS_NOT_CONFIGURED",),
        evidence={"mandatory": False},
    )


def _validate_bindings(
    *,
    control_totals: ControlTotalsContract,
    input_bindings: CheckInputBinding,
    snapshot: ControlTotalSnapshot | None,
    base_evidence: dict[str, Any],
) -> RawCheckOutcome | None:
    """Enforce cross-contract, cross-slice, and verified-snapshot anti-replay bindings."""
    binding_pointers: list[FeedbackPointer] = []
    reason_codes: set[str] = set()

    if control_totals.contract_id != input_bindings.contract_id:
        reason_codes.add("CONTROL_TOTALS_BINDING_MISMATCH")
        binding_pointers.append(
            FeedbackPointer(
                location="input_bindings.contract_id",
                rule_id="CONTROL_TOTALS_BINDING_MISMATCH",
                hint=(
                    f"Control-totals contract_id '{control_totals.contract_id}' does not match "
                    f"check binding '{input_bindings.contract_id}'."
                ),
            )
        )
    if (
        input_bindings.data_slice is not None
        and control_totals.data_slice != input_bindings.data_slice
    ):
        reason_codes.add("CONTROL_TOTALS_BINDING_MISMATCH")
        binding_pointers.append(
            FeedbackPointer(
                location="input_bindings.data_slice",
                rule_id="CONTROL_TOTALS_BINDING_MISMATCH",
                hint=(
                    f"Control-totals data_slice '{control_totals.data_slice}' does not match "
                    f"check binding '{input_bindings.data_slice}'."
                ),
            )
        )
    if snapshot is not None:
        if snapshot.snapshot_digest is None:
            reason_codes.add("CONTROL_TOTALS_SNAPSHOT_DIGEST_MISSING")
            binding_pointers.append(
                FeedbackPointer(
                    location="snapshot.snapshot_digest",
                    rule_id="CONTROL_TOTALS_SNAPSHOT_DIGEST_MISSING",
                    hint="Pinned snapshot must include a verified snapshot_digest (call with_computed_digest).",
                )
            )
        if snapshot.contract_id != input_bindings.contract_id or (
            snapshot.contract_id != control_totals.contract_id
        ):
            reason_codes.add("CONTROL_TOTALS_BINDING_MISMATCH")
            binding_pointers.append(
                FeedbackPointer(
                    location="snapshot.contract_id",
                    rule_id="CONTROL_TOTALS_BINDING_MISMATCH",
                    hint=(
                        f"Control-totals snapshot contract_id '{snapshot.contract_id}' does not match "
                        f"contract '{control_totals.contract_id}'."
                    ),
                )
            )
        if snapshot.data_slice != control_totals.data_slice:
            reason_codes.add("CONTROL_TOTALS_BINDING_MISMATCH")
            binding_pointers.append(
                FeedbackPointer(
                    location="snapshot.data_slice",
                    rule_id="CONTROL_TOTALS_BINDING_MISMATCH",
                    hint=(
                        f"Control-totals snapshot data_slice '{snapshot.data_slice}' does not match "
                        f"contract data_slice '{control_totals.data_slice}'."
                    ),
                )
            )

    if not binding_pointers:
        return None
    return RawCheckOutcome(
        outcome=CheckOutcome.BLOCK,
        failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
        summary="Control-totals provenance does not match exact CheckInputBinding, data_slice, or digest integrity.",
        pointers=tuple(binding_pointers),
        reason_codes=tuple(sorted(reason_codes)),
        evidence=base_evidence,
    )


def _validate_driver_support(
    *,
    control_totals: ControlTotalsContract,
    reader: ControlTotalsMetricReader | None,
    mandatory: bool,
    base_evidence: dict[str, Any],
) -> RawCheckOutcome | None:
    """Fail closed when reader is absent or lacks required metric support."""
    if reader is None:
        if mandatory:
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK,
                summary="Mandatory source.recon check has no supported read-only runtime driver.",
                pointers=(
                    FeedbackPointer(
                        location="source.recon",
                        rule_id="SOURCE_RECON_DRIVER_UNSUPPORTED",
                        hint="Configure a supported read-only driver (DuckDB or Databricks) for mandatory source.recon.",
                    ),
                ),
                reason_codes=("SOURCE_RECON_DRIVER_UNSUPPORTED",),
                evidence=base_evidence,
            )
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.ENVIRONMENT_PRECONDITION,
            summary="No read-only ControlTotalsMetricReader configured for source.recon.",
            reason_codes=("SOURCE_RECON_READER_MISSING",),
            evidence=base_evidence,
        )

    required_metrics: list[tuple[ControlTotalExpectation, ControlTotalMetricType]] = []
    for exp in control_totals.expectations:
        required_metrics.append((exp, exp.metric_type))
        if exp.reference_source is not None:
            ref_metric = exp.reference_source.metric_type or exp.metric_type
            required_metrics.append((exp, ref_metric))

    unsupported = [
        (exp, metric)
        for exp, metric in required_metrics
        if metric not in reader.supported_metrics
    ]
    if not unsupported:
        return None

    pointers = tuple(
        FeedbackPointer(
            location=f"{exp.target_asset or control_totals.target_asset}.{exp.expectation_id}",
            rule_id="SOURCE_RECON_METRIC_UNSUPPORTED",
            hint=f"Driver '{reader.driver_name}' does not support metric '{metric.value}'.",
        )
        for exp, metric in unsupported
    )
    return RawCheckOutcome(
        outcome=CheckOutcome.BLOCK if mandatory else CheckOutcome.INDETERMINATE,
        failure_class=CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK,
        summary=(
            f"Driver '{reader.driver_name}' does not support {len(unsupported)} "
            f"required control-total metric(s)."
        ),
        pointers=pointers,
        reason_codes=("SOURCE_RECON_METRIC_UNSUPPORTED",),
        evidence={
            **base_evidence,
            "unsupported_metrics": sorted({m.value for _, m in unsupported}),
        },
    )


def _resolve_baseline(
    *,
    control_totals: ControlTotalsContract,
    exp: ControlTotalExpectation,
    location: str,
    reader: ControlTotalsMetricReader,
    snapshot: ControlTotalSnapshot | None,
    mandatory: bool,
    base_evidence: dict[str, Any],
) -> tuple[str, float | None, str | None] | RawCheckOutcome:
    """Resolve one authoritative baseline scalar from inline, pinned snapshot, or reference asset."""
    in_snapshot = snapshot is not None and exp.expectation_id in snapshot.totals
    if (exp.expected_value is not None and in_snapshot) or (
        exp.reference_source is not None and in_snapshot
    ):
        return RawCheckOutcome(
            outcome=CheckOutcome.BLOCK,
            failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
            summary=(
                f"Ambiguous baseline for expectation '{exp.expectation_id}': "
                "both contract and snapshot define a baseline."
            ),
            pointers=(
                FeedbackPointer(
                    location=location,
                    rule_id="CONTROL_TOTALS_AMBIGUOUS_BASELINE",
                    hint="Specify baseline via inline expected_value, reference_source, OR snapshot — not multiple.",
                ),
            ),
            reason_codes=("CONTROL_TOTALS_AMBIGUOUS_BASELINE",),
            evidence=base_evidence,
        )

    if exp.expected_value is not None:
        return ("inline", exp.expected_value, None)
    if in_snapshot and snapshot is not None:
        return ("pinned_snapshot", snapshot.totals[exp.expectation_id], None)
    if exp.reference_source is not None:
        try:
            ref_obs = reader.read_reference_metric(control_totals, exp)
        except UnsupportedMetricError as exc:
            return _unsupported_metric_outcome(
                mandatory=mandatory,
                location=location,
                exc=exc,
                evidence=base_evidence,
            )
        except Exception as exc:
            return _reader_error_outcome(
                location=location,
                stage="reference",
                exc=exc,
                evidence=base_evidence,
            )
        return ("reference_asset", ref_obs.value, ref_obs.observation_fingerprint)

    return RawCheckOutcome(
        outcome=CheckOutcome.BLOCK,
        failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
        summary=f"Missing baseline value for expectation '{exp.expectation_id}'.",
        pointers=(
            FeedbackPointer(
                location=location,
                rule_id="CONTROL_TOTALS_BASELINE_MISSING",
                hint="Provide expected_value, reference_source, or a pinned snapshot entry for this expectation.",
            ),
        ),
        reason_codes=("CONTROL_TOTALS_BASELINE_MISSING",),
        evidence=base_evidence,
    )


def _evaluate_expectation(
    *,
    control_totals: ControlTotalsContract,
    exp: ControlTotalExpectation,
    reader: ControlTotalsMetricReader,
    snapshot: ControlTotalSnapshot | None,
    mandatory: bool,
    base_evidence: dict[str, Any],
) -> tuple[dict[str, Any], FeedbackPointer | None, set[str], bool] | RawCheckOutcome:
    """Evaluate a single control-total expectation against its resolved baseline."""
    asset = exp.target_asset or control_totals.target_asset
    location = f"{asset}.{exp.expectation_id}"

    baseline = _resolve_baseline(
        control_totals=control_totals,
        exp=exp,
        location=location,
        reader=reader,
        snapshot=snapshot,
        mandatory=mandatory,
        base_evidence=base_evidence,
    )
    if isinstance(baseline, RawCheckOutcome):
        return baseline
    baseline_source, expected_val, reference_fingerprint = baseline

    try:
        target_obs = reader.read_target_metric(control_totals, exp)
    except UnsupportedMetricError as exc:
        return _unsupported_metric_outcome(
            mandatory=mandatory,
            location=location,
            exc=exc,
            evidence=base_evidence,
        )
    except Exception as exc:
        return _reader_error_outcome(
            location=location,
            stage="target",
            exc=exc,
            evidence=base_evidence,
        )

    observed_val = target_obs.value
    tolerance_value = _resolve_tolerance_value(exp)

    if (
        expected_val is None
        or observed_val is None
        or not math.isfinite(expected_val)
        or not math.isfinite(observed_val)
    ):
        record = {
            "expectation_id": exp.expectation_id,
            "metric_type": exp.metric_type.value,
            "comparison": exp.comparison.value,
            "baseline_source": baseline_source,
            "expected_value": _json_safe_scalar(expected_val),
            "observed_value": _json_safe_scalar(observed_val),
            "abs_delta": None,
            "rel_delta": None,
            "tolerance": tolerance_value,
            "data_slice": control_totals.data_slice,
            "observation_fingerprint": target_obs.observation_fingerprint,
            "reference_fingerprint": reference_fingerprint,
            "passed": False,
        }
        pointer = FeedbackPointer(
            location=location,
            rule_id=f"CONTROL_TOTALS_{exp.metric_type.value}",
            hint=(
                f"Non-finite or NULL aggregate observed "
                f"(expected={_fmt_scalar(expected_val)}, observed={_fmt_scalar(observed_val)})."
            ),
        )
        return (
            record,
            pointer,
            {"CONTROL_TOTALS_NON_FINITE_OR_NULL", "CONTROL_TOTALS_MISMATCH"},
            False,
        )

    abs_delta = abs(observed_val - expected_val)
    if expected_val == 0.0:
        rel_delta: float | None = 0.0 if observed_val == 0.0 else None
    else:
        rel_delta = abs_delta / abs(expected_val)

    passed = _compare_scalars(
        expected=expected_val,
        observed=observed_val,
        abs_delta=abs_delta,
        rel_delta=rel_delta,
        exp=exp,
    )
    record = {
        "expectation_id": exp.expectation_id,
        "metric_type": exp.metric_type.value,
        "comparison": exp.comparison.value,
        "baseline_source": baseline_source,
        "expected_value": expected_val,
        "observed_value": observed_val,
        "abs_delta": abs_delta,
        "rel_delta": rel_delta,
        "tolerance": tolerance_value,
        "data_slice": control_totals.data_slice,
        "observation_fingerprint": target_obs.observation_fingerprint,
        "reference_fingerprint": reference_fingerprint,
        "passed": passed,
    }
    if passed:
        return (record, None, set(), True)

    tol_part = f", tol={tolerance_value}" if tolerance_value is not None else ""
    rel_part = f", rel_delta={rel_delta:.6g}" if rel_delta is not None else ""
    pointer = FeedbackPointer(
        location=location,
        rule_id=f"CONTROL_TOTALS_{exp.metric_type.value}",
        hint=(
            f"expected={expected_val:.6g}, observed={observed_val:.6g}, "
            f"abs_delta={abs_delta:.6g}{rel_part} ({exp.comparison.value}{tol_part})"
        ),
    )
    return (record, pointer, {"CONTROL_TOTALS_MISMATCH"}, False)


def _resolve_tolerance_value(exp: ControlTotalExpectation) -> float | None:
    if exp.comparison is ComparisonMode.ABS_TOL:
        return exp.abs_tol
    if exp.comparison is ComparisonMode.REL_TOL:
        return exp.rel_tol
    return None


def _compare_scalars(
    *,
    expected: float,
    observed: float,
    abs_delta: float,
    rel_delta: float | None,
    exp: ControlTotalExpectation,
) -> bool:
    mode = exp.comparison
    if mode is ComparisonMode.EXACT:
        return observed == expected
    if mode is ComparisonMode.ABS_TOL:
        if exp.abs_tol is None:
            return False
        return abs_delta <= exp.abs_tol
    if mode is ComparisonMode.REL_TOL:
        if exp.rel_tol is None:
            return False
        if expected == 0.0:
            return observed == 0.0
        return rel_delta is not None and rel_delta <= exp.rel_tol
    if mode is ComparisonMode.MAX_THRESHOLD:
        return observed <= expected
    if mode is ComparisonMode.MIN_THRESHOLD:
        return observed >= expected
    return False  # pragma: no cover - closed enum


def _fmt_scalar(value: float | None) -> str:
    if value is None:
        return "NULL"
    if not math.isfinite(value):
        return repr(value)
    return f"{value:.6g}"


def _json_safe_scalar(value: float | None) -> float | str | None:
    if value is None:
        return None
    if not math.isfinite(value):
        return repr(value)
    return value


def _unsupported_metric_outcome(
    *,
    mandatory: bool,
    location: str,
    exc: UnsupportedMetricError,
    evidence: dict[str, Any],
) -> RawCheckOutcome:
    cleaned = redact_text(str(exc), max_chars=160) or "Unsupported control-totals metric"
    return RawCheckOutcome(
        outcome=CheckOutcome.BLOCK if mandatory else CheckOutcome.INDETERMINATE,
        failure_class=CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK,
        summary=f"Control-totals driver does not support requested metric: {cleaned}",
        pointers=(
            FeedbackPointer(
                location=location,
                rule_id="SOURCE_RECON_METRIC_UNSUPPORTED",
                hint=cleaned,
            ),
        ),
        reason_codes=("SOURCE_RECON_METRIC_UNSUPPORTED",),
        evidence={**evidence, "error_message": cleaned},
    )


def _reader_error_outcome(
    *,
    location: str,
    stage: str,
    exc: Exception,
    evidence: dict[str, Any],
) -> RawCheckOutcome:
    cleaned = redact_text(str(exc), max_chars=256)
    return RawCheckOutcome(
        outcome=CheckOutcome.INDETERMINATE,
        failure_class=CheckFailureClass.EXECUTION_ERROR,
        summary=f"Control-totals {stage} query failed ({type(exc).__name__}): {cleaned}",
        pointers=(
            FeedbackPointer(
                location=location,
                rule_id="SOURCE_RECON_QUERY_ERROR",
                hint=redact_text(f"{type(exc).__name__}: {cleaned}", max_chars=160),
            ),
        ),
        reason_codes=("SOURCE_RECON_QUERY_ERROR",),
        evidence={
            **evidence,
            "error_stage": stage,
            "error_type": type(exc).__name__,
            "error_message": cleaned,
        },
    )
