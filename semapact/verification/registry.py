"""Fail-closed registry for trusted, tiered independent verification checks."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from semapact.exceptions import ValidationError
from semapact.verification.models import (
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    CheckTier,
    FeedbackPointer,
)

_CHECK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class CheckTrustSource(str, Enum):
    """Explicit trusted provenance for a registered independent check."""

    BUILTIN = "BUILTIN"
    ALLOWLISTED_PROFILE = "ALLOWLISTED_PROFILE"
    PINNED_REF = "PINNED_REF"


@dataclass
class CheckExecutionContext:
    """Per-check isolated execution context passed to check handlers."""

    input_bindings: CheckInputBinding
    run_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RawCheckOutcome:
    """Unredacted handler return value normalized by TieredCheckExecutor."""

    outcome: CheckOutcome
    summary: str
    failure_class: CheckFailureClass = CheckFailureClass.NONE
    pointers: tuple[FeedbackPointer, ...] = ()
    reason_codes: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)


CheckHandler = Callable[[CheckExecutionContext], RawCheckOutcome]


@dataclass(frozen=True)
class CheckSpec:
    """Trusted specification for one independent verification check."""

    check_id: str
    tier: CheckTier
    handler: CheckHandler
    trust_source: CheckTrustSource
    hard_gate: bool = True
    description: str = ""


class CheckRegistry:
    """Deterministic, fail-closed registry of independent checks."""

    def __init__(self) -> None:
        self._checks: dict[str, CheckSpec] = {}

    def register(self, spec: CheckSpec) -> None:
        """Register one trusted check specification; fail closed on invalid or duplicate entries."""
        if not isinstance(spec, CheckSpec):
            raise ValidationError("CheckRegistry.register requires a CheckSpec instance")

        cleaned_id = spec.check_id.strip() if isinstance(spec.check_id, str) else ""
        if not _CHECK_ID_RE.match(cleaned_id):
            raise ValidationError(
                f"Invalid check_id {spec.check_id!r}; expected lowercase identifier "
                "'^[a-z0-9][a-z0-9._-]*$'"
            )
        if not isinstance(spec.tier, CheckTier):
            raise ValidationError(f"Unsupported check tier: {spec.tier!r}")
        if not isinstance(spec.trust_source, CheckTrustSource):
            raise ValidationError(
                f"Untrusted or invalid check trust_source: {spec.trust_source!r}"
            )
        if not callable(spec.handler):
            raise ValidationError(f"Check '{cleaned_id}' handler must be callable")
        if cleaned_id in self._checks:
            raise ValidationError(f"Check '{cleaned_id}' is already registered")

        normalized = CheckSpec(
            check_id=cleaned_id,
            tier=spec.tier,
            handler=spec.handler,
            trust_source=spec.trust_source,
            hard_gate=bool(spec.hard_gate),
            description=spec.description.strip(),
        )
        self._checks[cleaned_id] = normalized

    def get(self, check_id: str) -> CheckSpec:
        """Return the registered CheckSpec or fail closed with ValidationError."""
        cleaned_id = check_id.strip()
        spec = self._checks.get(cleaned_id)
        if spec is None:
            raise ValidationError(f"Unknown check '{cleaned_id}'")
        return spec

    def list_checks(self, *, tier: CheckTier | None = None) -> tuple[CheckSpec, ...]:
        """Return registered checks in deterministic `(tier_order, check_id)` order."""
        items = (
            spec
            for spec in self._checks.values()
            if tier is None or spec.tier is tier
        )
        return tuple(sorted(items, key=lambda spec: (spec.tier.execution_order, spec.check_id)))

    def resolve_plan(
        self, check_ids: Sequence[str] | None = None
    ) -> tuple[CheckSpec, ...]:
        """Resolve an explicit or full execution plan in deterministic tier order.

        Fails closed if no checks are available, if `check_ids` is explicitly empty,
        or if any requested check ID is unknown.
        """
        if check_ids is None:
            specs = self.list_checks()
            if not specs:
                raise ValidationError("No checks are registered to execute")
            return specs

        if len(check_ids) == 0:
            raise ValidationError("Requested check execution plan must not be empty")

        resolved: dict[str, CheckSpec] = {}
        for raw_id in check_ids:
            spec = self.get(raw_id)
            resolved[spec.check_id] = spec
        return tuple(
            sorted(
                resolved.values(),
                key=lambda spec: (spec.tier.execution_order, spec.check_id),
            )
        )
