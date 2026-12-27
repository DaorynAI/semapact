"""Frozen application DTOs for trusted workflow listing and linting."""

from __future__ import annotations

from dataclasses import dataclass

from semapact.workflow.models import (
    PinnedWorkflow,
    WorkflowDefinition,
    WorkflowLintReport,
)


@dataclass(frozen=True, slots=True)
class WorkflowProfileSummary:
    """Summary metadata for one allowlisted installed workflow profile."""

    profile_name: str
    workflow_id: str
    version: str
    description: str
    source_ref: str
    canonical_digest: str


@dataclass(frozen=True, slots=True)
class WorkflowLintOutcome:
    """Typed outcome of linting a pinned workflow or offline workflow file."""

    report: WorkflowLintReport
    pinned: PinnedWorkflow | None
    definition: WorkflowDefinition | None
    source_label: str
