"""Immutable Pydantic v2 domain models for declarative trusted workflows (#132).

Pure domain module with zero I/O, runtime, or orchestration framework dependencies.
"""

from __future__ import annotations

import hashlib
import re
from enum import Enum
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    field_validator,
    model_validator,
)

from semapact.utils.deterministic import canonical_compact_json
from semapact.verification.models import CHECK_ID_RE, SHA256_RE
from semapact.versioning import normalize_semver

WORKFLOW_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
STEP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
ACTION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]*$")
EVENT_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]*$")
GIT_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class WorkflowModel(BaseModel):
    """Shared strict immutable base model for workflow domain DTOs."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class TerminalState(str, Enum):
    """Closed vocabulary of terminal workflow states."""

    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"
    ABORTED = "ABORTED"


TERMINAL_STATES: frozenset[str] = frozenset(state.value for state in TerminalState)


def _validate_non_empty_text(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty")
    return cleaned


def _validate_unique_tokens(
    values: tuple[str, ...],
    *,
    pattern: re.Pattern[str],
    field_name: str,
    require_non_empty: bool,
) -> tuple[str, ...]:
    if require_non_empty and not values:
        raise ValueError(f"{field_name} must contain at least one entry")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(f"{field_name} must not contain empty values")
        if not pattern.match(cleaned):
            raise ValueError(
                f"Invalid {field_name} entry {raw!r}; must match {pattern.pattern!r}"
            )
        if cleaned in seen:
            raise ValueError(f"Duplicate {field_name} entry: {cleaned!r}")
        seen.add(cleaned)
        normalized.append(cleaned)
    return tuple(normalized)


def _validate_step_id(value: str) -> str:
    cleaned = value.strip()
    if cleaned in TERMINAL_STATES:
        raise ValueError(f"step_id {cleaned!r} collides with reserved terminal state")
    if not STEP_ID_RE.match(cleaned):
        raise ValueError(
            f"Invalid step_id {value!r}; must match {STEP_ID_RE.pattern!r}"
        )
    return cleaned


class WorkflowBudgets(WorkflowModel):
    """Hard execution budgets bounding retries, back-edges, wall time, and compute."""

    max_total_attempts: PositiveInt
    max_back_edges: NonNegativeInt
    max_wall_time_seconds: PositiveInt
    max_token_budget: PositiveInt | None = None
    max_cloud_compute_seconds: PositiveInt | None = None


class TaskStep(WorkflowModel):
    """Bounded agent/engineering work step gated by independent exit checks."""

    step_id: str
    kind: Literal["task"] = "task"
    description: str
    allowed_actions: tuple[str, ...] = ()
    exit_checks: tuple[str, ...]
    max_attempts: PositiveInt
    on_pass: str
    on_fail: str
    on_block: str = TerminalState.BLOCKED.value

    @field_validator("step_id")
    @classmethod
    def _check_step_id(cls, value: str) -> str:
        return _validate_step_id(value)

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str) -> str:
        return _validate_non_empty_text(value, "description")

    @field_validator("allowed_actions")
    @classmethod
    def _check_allowed_actions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_unique_tokens(
            value,
            pattern=ACTION_ID_RE,
            field_name="allowed_actions",
            require_non_empty=False,
        )

    @field_validator("exit_checks")
    @classmethod
    def _check_exit_checks(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_unique_tokens(
            value,
            pattern=CHECK_ID_RE,
            field_name="exit_checks",
            require_non_empty=True,
        )

    @field_validator("on_pass", "on_fail", "on_block")
    @classmethod
    def _check_route(cls, value: str) -> str:
        return _validate_non_empty_text(value, "route target")

    def routes(self) -> tuple[tuple[str, str], ...]:
        """Return deterministic (edge_label, target) transitions for this step."""
        return (
            ("on_pass", self.on_pass),
            ("on_fail", self.on_fail),
            ("on_block", self.on_block),
        )


class GateStep(WorkflowModel):
    """Deterministic verification/authorization gate backed by independent checks."""

    step_id: str
    kind: Literal["gate"] = "gate"
    description: str
    checks: tuple[str, ...]
    allowed_actions: tuple[str, ...] = ()
    required_operation: str | None = None
    on_pass: str
    on_fail: str
    on_block: str = TerminalState.BLOCKED.value

    @field_validator("step_id")
    @classmethod
    def _check_step_id(cls, value: str) -> str:
        return _validate_step_id(value)

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str) -> str:
        return _validate_non_empty_text(value, "description")

    @field_validator("checks")
    @classmethod
    def _check_checks(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_unique_tokens(
            value,
            pattern=CHECK_ID_RE,
            field_name="checks",
            require_non_empty=True,
        )

    @field_validator("allowed_actions")
    @classmethod
    def _check_allowed_actions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_unique_tokens(
            value,
            pattern=ACTION_ID_RE,
            field_name="allowed_actions",
            require_non_empty=False,
        )

    @field_validator("required_operation")
    @classmethod
    def _check_required_operation(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_empty_text(value, "required_operation")

    @field_validator("on_pass", "on_fail", "on_block")
    @classmethod
    def _check_route(cls, value: str) -> str:
        return _validate_non_empty_text(value, "route target")

    def routes(self) -> tuple[tuple[str, str], ...]:
        """Return deterministic (edge_label, target) transitions for this step."""
        return (
            ("on_pass", self.on_pass),
            ("on_fail", self.on_fail),
            ("on_block", self.on_block),
        )


class WaitStep(WorkflowModel):
    """Asynchronous yield/wait step preserving retry attempt budget across pause/resume."""

    step_id: str
    kind: Literal["wait"] = "wait"
    description: str
    expected_event_types: tuple[str, ...]
    timeout_seconds: PositiveInt
    preserve_attempt_budget: Literal[True] = True
    on_event: str
    on_timeout: str = TerminalState.BLOCKED.value
    on_cancel: str = TerminalState.ABORTED.value

    @field_validator("step_id")
    @classmethod
    def _check_step_id(cls, value: str) -> str:
        return _validate_step_id(value)

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str) -> str:
        return _validate_non_empty_text(value, "description")

    @field_validator("expected_event_types")
    @classmethod
    def _check_event_types(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_unique_tokens(
            value,
            pattern=EVENT_TYPE_RE,
            field_name="expected_event_types",
            require_non_empty=True,
        )

    @field_validator("on_event", "on_timeout", "on_cancel")
    @classmethod
    def _check_route(cls, value: str) -> str:
        return _validate_non_empty_text(value, "route target")

    def routes(self) -> tuple[tuple[str, str], ...]:
        """Return deterministic (edge_label, target) transitions for this step."""
        return (
            ("on_event", self.on_event),
            ("on_timeout", self.on_timeout),
            ("on_cancel", self.on_cancel),
        )


WorkflowStep = Annotated[
    TaskStep | GateStep | WaitStep,
    Field(discriminator="kind"),
]


class WorkflowDefinition(WorkflowModel):
    """Canonical declarative definition of one trusted SemaPact outer-loop workflow."""

    schema_version: Literal["1.0"] = "1.0"
    workflow_id: str
    version: str
    description: str
    entry_step: str
    budgets: WorkflowBudgets
    steps: tuple[WorkflowStep, ...]

    @field_validator("workflow_id")
    @classmethod
    def _check_workflow_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not WORKFLOW_ID_RE.match(cleaned):
            raise ValueError(
                f"Invalid workflow_id {value!r}; must match {WORKFLOW_ID_RE.pattern!r}"
            )
        return cleaned

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        return normalize_semver(value)

    @field_validator("description", "entry_step")
    @classmethod
    def _check_required_text(cls, value: str) -> str:
        return _validate_non_empty_text(value, "workflow field")

    @field_validator("steps")
    @classmethod
    def _check_unique_steps(cls, value: tuple[WorkflowStep, ...]) -> tuple[WorkflowStep, ...]:
        if not value:
            raise ValueError("WorkflowDefinition must declare at least one step")
        seen: set[str] = set()
        for step in value:
            if step.step_id in seen:
                raise ValueError(f"Duplicate step_id {step.step_id!r} in workflow")
            seen.add(step.step_id)
        return value

    def step_map(self) -> dict[str, WorkflowStep]:
        """Return a mapping of step_id -> WorkflowStep."""
        return {step.step_id: step for step in self.steps}

    def canonical_digest(self) -> str:
        """Compute deterministic SHA-256 digest over canonical JSON of this definition."""
        encoded = canonical_compact_json(self.model_dump(mode="json")).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


class PinnedWorkflow(WorkflowModel):
    """Immutable workflow provenance envelope returned exclusively by TrustedWorkflowLoader."""

    definition: WorkflowDefinition
    source_kind: Literal["installed_profile", "protected_git_ref"]
    source_ref: str
    resolved_commit_sha: str | None = None
    content_sha256: str
    canonical_digest: str

    @field_validator("source_ref")
    @classmethod
    def _check_source_ref(cls, value: str) -> str:
        return _validate_non_empty_text(value, "source_ref")

    @field_validator("resolved_commit_sha")
    @classmethod
    def _check_resolved_commit_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not GIT_COMMIT_SHA_RE.match(cleaned):
            raise ValueError(
                f"resolved_commit_sha must be a 40-hex commit SHA, got {value!r}"
            )
        return cleaned

    @field_validator("content_sha256", "canonical_digest")
    @classmethod
    def _check_sha256(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not SHA256_RE.match(cleaned):
            raise ValueError(f"Digest must match 'sha256:<64 hex>', got {value!r}")
        return cleaned

    @model_validator(mode="after")
    def _verify_provenance_invariants(self) -> PinnedWorkflow:
        if self.source_kind == "protected_git_ref":
            if self.resolved_commit_sha is None:
                raise ValueError(
                    "protected_git_ref PinnedWorkflow requires a 40-hex resolved_commit_sha"
                )
        elif self.resolved_commit_sha is not None:
            raise ValueError(
                "installed_profile PinnedWorkflow must have resolved_commit_sha=None"
            )

        expected_digest = self.definition.canonical_digest()
        if self.canonical_digest != expected_digest:
            raise ValueError(
                "PinnedWorkflow.canonical_digest does not match definition.canonical_digest()"
            )
        return self


class WorkflowLintIssue(WorkflowModel):
    """One deterministic workflow lint diagnostic."""

    code: str
    path: str
    message: str
    severity: Literal["error", "warning"] = "error"

    @field_validator("code", "path", "message")
    @classmethod
    def _check_text(cls, value: str) -> str:
        return _validate_non_empty_text(value, "lint issue field")


class WorkflowLintReport(WorkflowModel):
    """Structured result of fail-closed structural & check-ID workflow linting."""

    valid: bool
    issues: tuple[WorkflowLintIssue, ...] = ()
    workflow_id: str | None = None
    canonical_digest: str | None = None
