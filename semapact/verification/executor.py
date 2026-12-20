"""Tiered fail-fast executor for independent verification checks."""

from __future__ import annotations

import copy
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from semapact.utils.deterministic import deterministic_uuid5
from semapact.verification.models import (
    CheckExecutionBatch,
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    CheckResult,
    CheckTier,
    build_check_result,
)
from semapact.verification.registry import (
    CheckExecutionContext,
    CheckRegistry,
    CheckSpec,
    RawCheckOutcome,
)

SEMAPACT_CHECK_EVALUATION_NAMESPACE = uuid.UUID("34b208f7-00d7-4f8b-8bf9-d7d25d27b10d")

_NON_PASS_OUTCOMES = frozenset(
    {CheckOutcome.FAIL, CheckOutcome.BLOCK, CheckOutcome.INDETERMINATE}
)

_OUTCOME_SEVERITY: dict[CheckOutcome, int] = {
    CheckOutcome.SKIPPED: 0,
    CheckOutcome.PASS: 1,
    CheckOutcome.FAIL: 2,
    CheckOutcome.INDETERMINATE: 3,
    CheckOutcome.BLOCK: 4,
}


def _default_utc_clock() -> datetime:
    return datetime.now(timezone.utc)


class TieredCheckExecutor:
    """Execute checks in deterministic `L0 -> L1 -> L2` order with fast-fail short-circuiting."""

    def __init__(
        self,
        registry: CheckRegistry,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._registry = registry
        self._clock = clock or _default_utc_clock

    def execute(
        self,
        *,
        input_bindings: CheckInputBinding,
        check_ids: Sequence[str] | None = None,
        run_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> CheckExecutionBatch:
        """Run checks in strict tier order, short-circuiting expensive tiers on earlier failure."""
        plan = self._registry.resolve_plan(check_ids)
        base_metadata = copy.deepcopy(dict(metadata)) if metadata is not None else {}

        results: list[CheckResult] = []
        short_circuit_tier: CheckTier | None = None
        short_circuit_checks: list[str] = []

        for tier in (CheckTier.L0_STATIC, CheckTier.L1_LOCAL_EXEC, CheckTier.L2_CLOUD_RUNTIME):
            tier_specs = [spec for spec in plan if spec.tier is tier]
            if not tier_specs:
                continue

            if short_circuit_tier is not None:
                now = self._clock().astimezone(timezone.utc)
                for spec in tier_specs:
                    results.append(
                        build_check_result(
                            check_id=spec.check_id,
                            tier=spec.tier,
                            outcome=CheckOutcome.SKIPPED,
                            failure_class=CheckFailureClass.SHORT_CIRCUITED,
                            input_bindings=input_bindings,
                            summary=(
                                f"Skipped {spec.tier.value} check because "
                                f"{short_circuit_tier.value} failed."
                            ),
                            evidence={
                                "short_circuited_by_tier": short_circuit_tier.value,
                                "short_circuited_by_checks": sorted(short_circuit_checks),
                            },
                            recorded_at=now,
                            duration_ms=0,
                        )
                    )
                continue

            tier_trigger_checks: list[str] = []
            for spec in tier_specs:
                result = self._run_single(
                    spec=spec,
                    input_bindings=input_bindings,
                    run_id=run_id,
                    base_metadata=base_metadata,
                )
                results.append(result)
                should_short_circuit = result.outcome in _NON_PASS_OUTCOMES and (
                    tier is CheckTier.L0_STATIC
                    or (tier is CheckTier.L1_LOCAL_EXEC and spec.hard_gate)
                )
                if should_short_circuit:
                    tier_trigger_checks.append(spec.check_id)

            if tier_trigger_checks:
                short_circuit_tier = tier
                short_circuit_checks = tier_trigger_checks

        batch_recorded_at = self._clock().astimezone(timezone.utc)
        overall_outcome = _resolve_overall_outcome(results)
        evaluation_id = deterministic_uuid5(
            SEMAPACT_CHECK_EVALUATION_NAMESPACE,
            {
                "run_id": run_id,
                "binding_digest": input_bindings.binding_digest(),
                "recorded_at": batch_recorded_at.isoformat(),
                "checks": [
                    (r.check_id, r.outcome.value, r.fingerprint) for r in results
                ],
            },
        )
        return CheckExecutionBatch(
            evaluation_id=evaluation_id,
            run_id=run_id,
            input_bindings=input_bindings,
            results=tuple(results),
            short_circuited_at_tier=short_circuit_tier,
            overall_outcome=overall_outcome,
            recorded_at=batch_recorded_at,
        )

    def _run_single(
        self,
        *,
        spec: CheckSpec,
        input_bindings: CheckInputBinding,
        run_id: str | None,
        base_metadata: Mapping[str, Any],
    ) -> CheckResult:
        # Deep-copy context metadata per check so handlers cannot mutate caller/peer state.
        ctx = CheckExecutionContext(
            input_bindings=input_bindings.model_copy(deep=True),
            run_id=run_id,
            metadata=copy.deepcopy(dict(base_metadata)),
        )
        started = time.monotonic()
        try:
            raw = spec.handler(ctx)
            if not isinstance(raw, RawCheckOutcome):
                raise TypeError(
                    f"Check handler '{spec.check_id}' must return RawCheckOutcome"
                )
            elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
            return build_check_result(
                check_id=spec.check_id,
                tier=spec.tier,
                outcome=raw.outcome,
                failure_class=raw.failure_class,
                input_bindings=input_bindings,
                summary=raw.summary,
                pointers=raw.pointers,
                reason_codes=raw.reason_codes,
                evidence=raw.evidence,
                recorded_at=self._clock().astimezone(timezone.utc),
                duration_ms=elapsed_ms,
            )
        except Exception as exc:
            elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
            return build_check_result(
                check_id=spec.check_id,
                tier=spec.tier,
                outcome=CheckOutcome.INDETERMINATE,
                failure_class=CheckFailureClass.EXECUTION_ERROR,
                input_bindings=input_bindings,
                summary=f"Check execution error ({type(exc).__name__}): {exc}",
                evidence={
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                },
                recorded_at=self._clock().astimezone(timezone.utc),
                duration_ms=elapsed_ms,
            )


def _resolve_overall_outcome(results: Sequence[CheckResult]) -> CheckOutcome:
    if not results:
        return CheckOutcome.INDETERMINATE
    return max(results, key=lambda r: _OUTCOME_SEVERITY[r.outcome]).outcome
