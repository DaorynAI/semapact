"""Pure domain read-only source-recon control-totals evaluation engine.

Decoupled from all runtime/database drivers via ``ControlTotalsMetricReader``.
Enforces:
- Cross-contract and cross-slice anti-replay binding checks.
- Fail-closed mandatory policy (unsupported driver/metric -> BLOCK + UNSUPPORTED_MANDATORY_CHECK).
- Aggregate-only scalar evidence routed through ``semapact.verification.redaction`` (zero raw rows).
- Deterministic FeedbackPointers for external agent repair and stable SHA-256 fingerprints.
"""

from __future__ import annotations

import math
from typing import Any, Protocol, runtime_checkable

from pydantic import Field, field_validator

from semapact.verification.control_totals import (
    ComparisonMode,
    ControlTotalExpectation,
    ControlTotalMetricType,
    ControlTotalsContract,
    ControlTotalSnapshot,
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

    contract_digest = control_totals.contract_digest()
    base_evidence: dict[str, Any] = {
        "contract_id": control_totals.contract_id,
        "contract_digest": contract_digest,
        "target_asset": control_totals.target_asset,
        "data_slice": control_totals.data_slice,
        "mandatory": mandatory,
        "driver_name": reader.driver_name if reader is not None else None,
        "snapshot_digest": snapshot.compute_snapshot_digest() if snapshot is not None else None,
        "expectation_count": len(control_totals.expectations),
    }

    # 1. Cross-contract and cross-slice anti-replay binding verification
    binding_pointers: list[FeedbackPointer] = []
    if control_totals.contract_id != input_bindings.contract_id:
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
        if snapshot.contract_id != input_bindings.contract_id or (
            snapshot.contract_id != control_totals.contract_id
        ):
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
        if (
            snapshot.snapshot_digest is not None
            and snapshot.snapshot_digest != snapshot.compute_snapshot_digest()
        ):
            binding_pointers.append(
                FeedbackPointer(
                    location="snapshot.snapshot_digest",
                    rule_id="CONTROL_TOTALS_SNAPSHOT_DIGEST_MISMATCH",
                    hint="Pinned snapshot digest failed canonical integrity verification.",
                )
            )

    if binding_pointers:
        return RawCheckOutcome(
            outcome=CheckOutcome.BLOCK,
            failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
            summary="Control-totals provenance does not match exact CheckInputBinding or data_slice.",
            pointers=tuple(binding_pointers),
            reason_codes=("CONTROL_TOTALS_BINDING_MISMATCH",),
            evidence=base_evidence,
        )

    # 2. Fail-closed runtime driver capability check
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
    if unsupported:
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

    # 3. Evaluate each expectation in deterministic order
    expectation_records: list[dict[str, Any]] = []
    failure_pointers: list[FeedbackPointer] = []
    reason_codes: set[str] = set()
    passed_count = 0

    for exp in control_totals.expectations:
        asset = exp.target_asset or control_totals.target_asset
        location = f"{asset}.{exp.expectation_id}"

        # Resolve baseline expected value from exactly one trusted source
        in_snapshot = snapshot is not None and exp.expectation_id in snapshot.totals
        if (exp.expected_value is not None and in_snapshot) or (
            exp.reference_source is not None and in_snapshot
        ):
            return RawCheckOutcome(
                outcome=CheckOutcome.BLOCK,
                failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
                summary=f"Ambiguous baseline for expectation '{exp.expectation_id}': both contract and snapshot define a baseline.",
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

        baseline_source: str
        expected_val: float | None = None
        reference_fingerprint: str | None = None

        if exp.expected_value is not None:
            baseline_source = "inline"
            expected_val = exp.expected_value
        elif in_snapshot and snapshot is not None:
            baseline_source = "pinned_snapshot"
            expected_val = snapshot.totals[exp.expectation_id]
        elif exp.reference_source is not None:
            baseline_source = "reference_asset"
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
            expected_val = ref_obs.value
            reference_fingerprint = ref_obs.observation_fingerprint
        else:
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
            reason_codes.add("CONTROL_TOTALS_NON_FINITE_OR_NULL")
            reason_codes.add("CONTROL_TOTALS_MISMATCH")
            failure_pointers.append(
                FeedbackPointer(
                    location=location,
                    rule_id=f"CONTROL_TOTALS_{exp.metric_type.value}",
                    hint=(
                        f"Non-finite or NULL aggregate observed "
                        f"(expected={_fmt_scalar(expected_val)}, observed={_fmt_scalar(observed_val)})."
                    ),
                )
            )
            expectation_records.append(
                {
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
            )
            continue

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
        expectation_records.append(
            {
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
        )

        if passed:
            passed_count += 1
        else:
            reason_codes.add("CONTROL_TOTALS_MISMATCH")
            tol_part = f", tol={tolerance_value}" if tolerance_value is not None else ""
            rel_part = f", rel_delta={rel_delta:.6g}" if rel_delta is not None else ""
            failure_pointers.append(
                FeedbackPointer(
                    location=location,
                    rule_id=f"CONTROL_TOTALS_{exp.metric_type.value}",
                    hint=(
                        f"expected={expected_val:.6g}, observed={observed_val:.6g}, "
                        f"abs_delta={abs_delta:.6g}{rel_part} ({exp.comparison.value}{tol_part})"
                    ),
                )
            )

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
