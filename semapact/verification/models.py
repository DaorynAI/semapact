"""Immutable, deterministic models for independent verification checks."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from semapact.utils.deterministic import canonical_compact_json
from semapact.verification.redaction import (
    MAX_FEEDBACK_POINTERS,
    MAX_FEEDBACK_SUMMARY_CHARS,
    MAX_POINTER_HINT_CHARS,
    MAX_POINTER_LOCATION_CHARS,
    MAX_POINTER_RULE_ID_CHARS,
    contains_forbidden_sample_keys,
    contains_unredacted_secrets,
    redact_payload,
    redact_text,
)

_CHECK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

# Public single-authority aliases for cross-domain reuse.
CHECK_ID_RE = _CHECK_ID_RE
SHA256_RE = _SHA256_RE


class VerificationModel(BaseModel):
    """Shared frozen base for verification domain DTOs."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class CheckTier(str, Enum):
    """Ordered verification cost tiers for fail-fast execution."""

    L0_STATIC = "L0_STATIC"
    L1_LOCAL_EXEC = "L1_LOCAL_EXEC"
    L2_CLOUD_RUNTIME = "L2_CLOUD_RUNTIME"

    @property
    def execution_order(self) -> int:
        """Return deterministic tier sort order (L0 -> L1 -> L2)."""
        return _TIER_ORDER[self]


_TIER_ORDER: dict[CheckTier, int] = {
    CheckTier.L0_STATIC: 0,
    CheckTier.L1_LOCAL_EXEC: 1,
    CheckTier.L2_CLOUD_RUNTIME: 2,
}


class CheckOutcome(str, Enum):
    """Authoritative independent check outcomes."""

    PASS = "PASS"  # noqa: S105
    FAIL = "FAIL"
    BLOCK = "BLOCK"
    INDETERMINATE = "INDETERMINATE"
    SKIPPED = "SKIPPED"


class CheckFailureClass(str, Enum):
    """Stable machine-readable failure classification vocabulary."""

    NONE = "NONE"
    SCHEMA_SYNTAX = "SCHEMA_SYNTAX"
    GOVERNANCE_POLICY = "GOVERNANCE_POLICY"
    NON_WEAKENING_VIOLATION = "NON_WEAKENING_VIOLATION"
    RUNTIME_SCHEMA_DRIFT = "RUNTIME_SCHEMA_DRIFT"
    DATA_QUALITY_FAILURE = "DATA_QUALITY_FAILURE"
    CONTROL_TOTALS_MISMATCH = "CONTROL_TOTALS_MISMATCH"
    ENVIRONMENT_PRECONDITION = "ENVIRONMENT_PRECONDITION"
    UNSUPPORTED_MANDATORY_CHECK = "UNSUPPORTED_MANDATORY_CHECK"
    EXECUTION_ERROR = "EXECUTION_ERROR"
    SHORT_CIRCUITED = "SHORT_CIRCUITED"


class ArtifactDigestBinding(VerificationModel):
    """Immutable binding for one companion artifact path and SHA-256 content digest."""

    path: str
    sha256: str

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("companion artifact path must not be empty")
        if ".." in cleaned.split("/"):
            raise ValueError("companion artifact path must not contain parent traversal segments")
        return cleaned

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not _SHA256_RE.match(cleaned):
            raise ValueError("companion artifact sha256 must match 'sha256:<64 hex>'")
        return cleaned


class CheckInputBinding(VerificationModel):
    """Exact input provenance bound to an independent check result.

    Prevents reusing a PASS result across contract revisions, companion artifact
    edits, environments, runtime executions, or data slices.
    """

    contract_id: str
    candidate_revision_ref: str
    base_revision_ref: str | None = None
    companion_artifact_digests: tuple[ArtifactDigestBinding, ...] = ()
    environment: str | None = None
    runtime_run_id: str | None = None
    data_slice: str | None = None
    tool_version: str | None = None

    @field_validator("contract_id", "candidate_revision_ref")
    @classmethod
    def _require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("required input binding field must not be empty")
        return cleaned

    @field_validator(
        "base_revision_ref",
        "environment",
        "runtime_run_id",
        "data_slice",
        "tool_version",
    )
    @classmethod
    def _normalize_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("companion_artifact_digests")
    @classmethod
    def _sort_and_dedupe_companions(
        cls, value: tuple[ArtifactDigestBinding, ...]
    ) -> tuple[ArtifactDigestBinding, ...]:
        seen: dict[str, str] = {}
        for item in value:
            if item.path in seen and seen[item.path] != item.sha256:
                raise ValueError(
                    f"Conflicting digests for companion artifact '{item.path}'"
                )
            seen[item.path] = item.sha256
        return tuple(
            ArtifactDigestBinding(path=path, sha256=digest)
            for path, digest in sorted(seen.items())
        )

    def binding_digest(self) -> str:
        """Return deterministic SHA-256 digest over all exact input bindings."""
        encoded = canonical_compact_json(self.model_dump(mode="json")).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"

    def matches(self, other: CheckInputBinding) -> bool:
        """Return True iff another binding matches every exact provenance field."""
        return self.binding_digest() == other.binding_digest()


class FeedbackPointer(VerificationModel):
    """One concise, redacted location/rule pointer for the external agent inner loop."""

    location: str
    rule_id: str | None = None
    hint: str

    @field_validator("location")
    @classmethod
    def _require_location(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("feedback pointer location must not be empty")
        return cleaned

    @field_validator("rule_id")
    @classmethod
    def _normalize_rule_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("hint")
    @classmethod
    def _require_non_empty_hint(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("feedback pointer hint must not be empty")
        return cleaned


class AgentFeedbackSummary(VerificationModel):
    """Token-budgeted, redacted feedback DTO tailored for external agent repair steps."""

    check_id: str
    outcome: CheckOutcome
    failure_class: CheckFailureClass
    fingerprint: str
    summary: str
    pointers: tuple[FeedbackPointer, ...] = ()
    truncated_pointer_count: int = Field(default=0, ge=0)

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("feedback summary must not be empty")
        if len(cleaned) > MAX_FEEDBACK_SUMMARY_CHARS:
            raise ValueError(
                f"feedback summary exceeds hard cap ({MAX_FEEDBACK_SUMMARY_CHARS} chars)"
            )
        if contains_unredacted_secrets(cleaned):
            raise ValueError(
                "AgentFeedbackSummary summary must not contain unredacted secrets; "
                "route through build_check_result / redact_text"
            )
        return cleaned

    @field_validator("pointers")
    @classmethod
    def _validate_pointer_cap(
        cls, value: tuple[FeedbackPointer, ...]
    ) -> tuple[FeedbackPointer, ...]:
        if len(value) > MAX_FEEDBACK_POINTERS:
            raise ValueError(
                f"feedback pointers exceed hard cap ({MAX_FEEDBACK_POINTERS} items)"
            )
        for ptr in value:
            if len(ptr.location) > MAX_POINTER_LOCATION_CHARS:
                raise ValueError(
                    f"feedback pointer location exceeds hard cap ({MAX_POINTER_LOCATION_CHARS} chars)"
                )
            if ptr.rule_id is not None and len(ptr.rule_id) > MAX_POINTER_RULE_ID_CHARS:
                raise ValueError(
                    f"feedback pointer rule_id exceeds hard cap ({MAX_POINTER_RULE_ID_CHARS} chars)"
                )
            if len(ptr.hint) > MAX_POINTER_HINT_CHARS:
                raise ValueError(
                    f"feedback pointer hint exceeds hard cap ({MAX_POINTER_HINT_CHARS} chars)"
                )
            if (
                contains_unredacted_secrets(ptr.location)
                or (ptr.rule_id is not None and contains_unredacted_secrets(ptr.rule_id))
                or contains_unredacted_secrets(ptr.hint)
            ):
                raise ValueError(
                    "AgentFeedbackSummary pointers must not contain unredacted secrets; "
                    "route through build_check_result / redact_text"
                )
        return value


class CheckResult(VerificationModel):
    """Authoritative, redacted, revision-bound result of one independent check."""

    result_version: Literal["1"] = "1"
    check_id: str
    tier: CheckTier
    outcome: CheckOutcome
    failure_class: CheckFailureClass
    fingerprint: str
    input_bindings: CheckInputBinding
    verifier_authority: Literal["independent"] = "independent"
    evidence: dict[str, Any] = Field(default_factory=dict)
    feedback_summary: AgentFeedbackSummary
    recorded_at: datetime
    duration_ms: int = Field(ge=0)

    @field_validator("check_id")
    @classmethod
    def _validate_check_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not _CHECK_ID_RE.match(cleaned):
            raise ValueError(
                "check_id must match lowercase identifier pattern '^[a-z0-9][a-z0-9._-]*$'"
            )
        return cleaned

    @field_validator("fingerprint")
    @classmethod
    def _validate_fingerprint(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not _SHA256_RE.match(cleaned):
            raise ValueError("fingerprint must match 'sha256:<64 hex>'")
        return cleaned

    @field_validator("recorded_at")
    @classmethod
    def _validate_utc_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware")
        return value.astimezone(timezone.utc)

    @field_validator("evidence")
    @classmethod
    def _validate_redacted_evidence(cls, value: dict[str, Any]) -> dict[str, Any]:
        if contains_forbidden_sample_keys(value):
            raise ValueError(
                "CheckResult evidence must not contain raw row/sample keys; "
                "route evidence through build_check_result / redact_payload"
            )
        if contains_unredacted_secrets(value):
            raise ValueError(
                "CheckResult evidence must not contain unredacted sensitive keys or secrets; "
                "route evidence through build_check_result / redact_payload"
            )
        return value

    @model_validator(mode="after")
    def _validate_invariants(self) -> CheckResult:
        if self.outcome is CheckOutcome.PASS and self.failure_class is not CheckFailureClass.NONE:
            raise ValueError("PASS check result must use failure_class=NONE")
        if (
            self.outcome is CheckOutcome.SKIPPED
            and self.failure_class is not CheckFailureClass.SHORT_CIRCUITED
        ):
            raise ValueError("SKIPPED check result must use failure_class=SHORT_CIRCUITED")
        if self.outcome in {
            CheckOutcome.FAIL,
            CheckOutcome.BLOCK,
            CheckOutcome.INDETERMINATE,
        } and self.failure_class in {
            CheckFailureClass.NONE,
            CheckFailureClass.SHORT_CIRCUITED,
        }:
            raise ValueError(
                f"{self.outcome.value} check result requires a concrete non-NONE failure_class"
            )
        if (
            self.feedback_summary.check_id != self.check_id
            or self.feedback_summary.outcome != self.outcome
            or self.feedback_summary.failure_class != self.failure_class
            or self.feedback_summary.fingerprint != self.fingerprint
        ):
            raise ValueError("feedback_summary metadata must match CheckResult")
        return self


class CheckExecutionBatch(VerificationModel):
    """Deterministic collection of CheckResults emitted by one tiered evaluation."""

    evaluation_id: str
    run_id: str | None = None
    input_bindings: CheckInputBinding
    results: tuple[CheckResult, ...]
    short_circuited_at_tier: CheckTier | None = None
    overall_outcome: CheckOutcome
    recorded_at: datetime

    @field_validator("evaluation_id")
    @classmethod
    def _require_evaluation_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("evaluation_id must not be empty")
        return cleaned

    @field_validator("run_id")
    @classmethod
    def _normalize_run_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("recorded_at")
    @classmethod
    def _validate_utc_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("recorded_at must be timezone-aware")
        return value.astimezone(timezone.utc)


def compute_check_fingerprint(
    *,
    check_id: str,
    tier: CheckTier,
    outcome: CheckOutcome,
    failure_class: CheckFailureClass,
    locations: Sequence[str] = (),
    rule_ids: Sequence[str] = (),
    reason_codes: Sequence[str] = (),
) -> str:
    """Compute a stable SHA-256 fingerprint for no-progress and oscillation detection.

    Deliberately excludes timestamps, durations, free-form prose, and runtime run IDs
    so repeated identical failures produce the exact same fingerprint across restarts.
    """
    payload = {
        "check_id": check_id.strip(),
        "tier": tier.value,
        "outcome": outcome.value,
        "failure_class": failure_class.value,
        "locations": sorted({loc.strip() for loc in locations if loc.strip()}),
        "rule_ids": sorted({rid.strip() for rid in rule_ids if rid.strip()}),
        "reason_codes": sorted({code.strip() for code in reason_codes if code.strip()}),
    }
    encoded = canonical_compact_json(payload).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def build_check_result(
    *,
    check_id: str,
    tier: CheckTier,
    outcome: CheckOutcome,
    failure_class: CheckFailureClass,
    input_bindings: CheckInputBinding,
    summary: str,
    recorded_at: datetime,
    duration_ms: int,
    pointers: Sequence[FeedbackPointer] = (),
    reason_codes: Sequence[str] = (),
    evidence: Mapping[str, Any] | None = None,
) -> CheckResult:
    """Construct a redacted, fingerprinted, context-bounded CheckResult."""
    # Redact all pointers first so fingerprints stay stable even if dynamic credentials
    # appeared in raw locations/rule_ids, and apply hard length caps for feedback_summary.
    redacted_all_pointers = sorted(
        (
            FeedbackPointer(
                location=redact_text(ptr.location, max_chars=MAX_POINTER_LOCATION_CHARS),
                rule_id=(
                    redact_text(ptr.rule_id, max_chars=MAX_POINTER_RULE_ID_CHARS)
                    if ptr.rule_id is not None
                    else None
                ),
                hint=redact_text(ptr.hint, max_chars=MAX_POINTER_HINT_CHARS),
            )
            for ptr in pointers
        ),
        key=lambda p: (p.location, p.rule_id or "", p.hint),
    )
    sanitized_pointers = tuple(redacted_all_pointers[:MAX_FEEDBACK_POINTERS])
    truncated_count = max(0, len(redacted_all_pointers) - MAX_FEEDBACK_POINTERS)

    fingerprint = compute_check_fingerprint(
        check_id=check_id,
        tier=tier,
        outcome=outcome,
        failure_class=failure_class,
        locations=[ptr.location for ptr in redacted_all_pointers],
        rule_ids=[ptr.rule_id for ptr in redacted_all_pointers if ptr.rule_id is not None],
        reason_codes=[redact_text(code) for code in reason_codes],
    )
    redacted_summary = redact_text(summary, max_chars=MAX_FEEDBACK_SUMMARY_CHARS)
    feedback = AgentFeedbackSummary(
        check_id=check_id.strip(),
        outcome=outcome,
        failure_class=failure_class,
        fingerprint=fingerprint,
        summary=redacted_summary or outcome.value,
        pointers=sanitized_pointers,
        truncated_pointer_count=truncated_count,
    )
    redacted_evidence = redact_payload(evidence)
    return CheckResult(
        check_id=check_id,
        tier=tier,
        outcome=outcome,
        failure_class=failure_class,
        fingerprint=fingerprint,
        input_bindings=input_bindings,
        evidence=redacted_evidence,
        feedback_summary=feedback,
        recorded_at=recorded_at,
        duration_ms=duration_ms,
    )


def serialize_check_result(result: CheckResult) -> str:
    """Serialize one CheckResult using compact deterministic canonical JSON."""
    return canonical_compact_json(result.model_dump(mode="json"))
