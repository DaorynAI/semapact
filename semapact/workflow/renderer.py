"""Deterministic workflow renderer supporting text, canonical JSON, and Mermaid (#132)."""

from __future__ import annotations

import json
from typing import Any, Literal

from semapact.workflow.models import (
    TERMINAL_STATES,
    GateStep,
    PinnedWorkflow,
    TaskStep,
    WaitStep,
    WorkflowDefinition,
    WorkflowStep,
)

RenderFormat = Literal["text", "json", "mermaid"]
_VALID_FORMATS: frozenset[str] = frozenset({"text", "json", "mermaid"})


def render_workflow(
    workflow: WorkflowDefinition | PinnedWorkflow,
    *,
    output_format: RenderFormat = "text",
) -> str:
    """Deterministically render a validated workflow definition or pinned workflow."""
    if output_format not in _VALID_FORMATS:
        raise ValueError(
            f"Unsupported workflow render format {output_format!r}; expected text, json, or mermaid"
        )
    if isinstance(workflow, PinnedWorkflow):
        pinned: PinnedWorkflow | None = workflow
        definition = workflow.definition
    else:
        pinned = None
        definition = workflow

    if output_format == "json":
        return _render_json(definition, pinned)
    if output_format == "mermaid":
        return _render_mermaid(definition)
    return _render_text(definition, pinned)


def _render_json(
    definition: WorkflowDefinition,
    pinned: PinnedWorkflow | None,
) -> str:
    pinned_block: dict[str, Any] | None = None
    if pinned is not None:
        pinned_block = {
            "source_kind": pinned.source_kind,
            "source_ref": pinned.source_ref,
            "resolved_commit_sha": pinned.resolved_commit_sha,
            "content_sha256": pinned.content_sha256,
        }
    payload = {
        "canonical_digest": (
            pinned.canonical_digest if pinned is not None else definition.canonical_digest()
        ),
        "pinned": pinned_block,
        "workflow": definition.model_dump(mode="json"),
    }
    return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True)


def _render_text(
    definition: WorkflowDefinition,
    pinned: PinnedWorkflow | None,
) -> str:
    digest = pinned.canonical_digest if pinned is not None else definition.canonical_digest()
    lines = [
        f"Workflow: {definition.workflow_id} (v{definition.version}, schema {definition.schema_version})",
        f"Description: {definition.description}",
        f"Entry step: {definition.entry_step}",
        f"Canonical digest: {digest}",
    ]
    if pinned is not None:
        lines.append(f"Pinned source: {pinned.source_kind} ({pinned.source_ref})")
        if pinned.resolved_commit_sha:
            lines.append(f"Resolved commit: {pinned.resolved_commit_sha}")
        lines.append(f"Content SHA-256: {pinned.content_sha256}")

    b = definition.budgets
    budget_parts = [
        f"max_total_attempts={b.max_total_attempts}",
        f"max_back_edges={b.max_back_edges}",
        f"max_wall_time_seconds={b.max_wall_time_seconds}",
    ]
    if b.max_token_budget is not None:
        budget_parts.append(f"max_token_budget={b.max_token_budget}")
    if b.max_cloud_compute_seconds is not None:
        budget_parts.append(f"max_cloud_compute_seconds={b.max_cloud_compute_seconds}")
    lines.append(f"Budgets: {', '.join(budget_parts)}")
    lines.append("Steps:")

    for step in definition.steps:
        lines.append(f"  - {step.step_id} [{step.kind}]: {step.description}")
        lines.append(f"      {_format_step_details(step)}")
        route_str = ", ".join(f"{edge} -> {target}" for edge, target in step.routes())
        lines.append(f"      routes: {route_str}")

    return "\n".join(lines)


def _format_step_details(step: WorkflowStep) -> str:
    if isinstance(step, TaskStep):
        actions = ", ".join(step.allowed_actions) or "none"
        checks = ", ".join(step.exit_checks)
        return (
            f"max_attempts={step.max_attempts}; "
            f"allowed_actions=[{actions}]; exit_checks=[{checks}]"
        )
    if isinstance(step, GateStep):
        checks = ", ".join(step.checks)
        parts = [f"checks=[{checks}]"]
        if step.allowed_actions:
            parts.append(f"allowed_actions=[{', '.join(step.allowed_actions)}]")
        if step.required_operation:
            parts.append(f"required_operation={step.required_operation.value}")
        return "; ".join(parts)
    if isinstance(step, WaitStep):
        events = ", ".join(step.expected_event_types)
        return (
            f"timeout_seconds={step.timeout_seconds}; "
            f"preserve_attempt_budget={step.preserve_attempt_budget}; "
            f"expected_event_types=[{events}]"
        )
    return ""  # pragma: no cover


def _sanitize_mermaid_label(raw: str) -> str:
    cleaned = " ".join(raw.split())
    cleaned = cleaned.replace('"', "'").replace("<", "(").replace(">", ")")
    return cleaned


def _mermaid_node_id(target: str) -> str:
    if target in TERMINAL_STATES:
        return f"terminal_{target}"
    return f"step_{target}"


def _render_mermaid(definition: WorkflowDefinition) -> str:
    lines = ["flowchart TD"]
    referenced_terminals: set[str] = set()

    for step in definition.steps:
        node_id = _mermaid_node_id(step.step_id)
        label = _sanitize_mermaid_label(f"{step.step_id} ({step.kind})")
        lines.append(f'    {node_id}["{label}"]')
        for _, target in step.routes():
            if target in TERMINAL_STATES:
                referenced_terminals.add(target)

    for terminal in sorted(referenced_terminals):
        term_node_id = _mermaid_node_id(terminal)
        lines.append(f'    {term_node_id}["{terminal}"]')

    for step in definition.steps:
        src_id = _mermaid_node_id(step.step_id)
        for edge_label, target in step.routes():
            safe_edge = _sanitize_mermaid_label(edge_label)
            dst_id = _mermaid_node_id(target)
            lines.append(f"    {src_id} -->|{safe_edge}| {dst_id}")

    return "\n".join(lines)
