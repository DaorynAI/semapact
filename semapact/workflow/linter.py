"""Fail-closed structural graph linter for trusted SemaPact workflow definitions (#132).

Pure domain module validating reachability, terminal completion paths, bounded cycles,
route targets, and check-ID allowlists in O(V + E) deterministic order.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Set as AbstractSet

from semapact.workflow.models import (
    TERMINAL_STATES,
    GateStep,
    TaskStep,
    TerminalState,
    WaitStep,
    WorkflowDefinition,
    WorkflowLintIssue,
    WorkflowLintReport,
    WorkflowStep,
)

_NON_SUCCESS_EDGES: frozenset[str] = frozenset({"on_fail", "on_block", "on_timeout", "on_cancel"})
_BLOCKING_OR_CANCEL_EDGES: frozenset[str] = frozenset({"on_block", "on_timeout", "on_cancel"})


def lint_workflow(
    definition: WorkflowDefinition,
    *,
    allowed_check_ids: AbstractSet[str] | None = None,
) -> WorkflowLintReport:
    """Validate structural graph invariants and optional check-ID allowlist."""
    issues: list[WorkflowLintIssue] = []
    step_map = definition.step_map()
    valid_targets = set(step_map.keys()) | set(TERMINAL_STATES)

    if definition.entry_step not in step_map:
        issues.append(
            WorkflowLintIssue(
                code="ENTRY_STEP_MISSING",
                path="entry_step",
                message=f"entry_step '{definition.entry_step}' is not declared in steps.",
            )
        )

    issues.extend(_check_route_targets(definition, valid_targets))
    issues.extend(_check_failure_routes(definition))
    issues.extend(_check_budget_consistency(definition))
    issues.extend(_check_reachability_and_completion(definition, step_map))
    issues.extend(_check_cycle_safety(definition, step_map))

    if allowed_check_ids is not None:
        issues.extend(_check_allowed_check_ids(definition, allowed_check_ids))

    sorted_issues = tuple(
        sorted(issues, key=lambda i: (i.severity, i.path, i.code, i.message))
    )
    has_errors = any(issue.severity == "error" for issue in sorted_issues)
    return WorkflowLintReport(
        valid=not has_errors,
        issues=sorted_issues,
        workflow_id=definition.workflow_id,
        canonical_digest=definition.canonical_digest(),
    )


def _check_route_targets(
    definition: WorkflowDefinition,
    valid_targets: set[str],
) -> list[WorkflowLintIssue]:
    issues: list[WorkflowLintIssue] = []
    for step in definition.steps:
        for edge_name, target in step.routes():
            if target not in valid_targets:
                issues.append(
                    WorkflowLintIssue(
                        code="UNKNOWN_ROUTE_TARGET",
                        path=f"steps[{step.step_id}].{edge_name}",
                        message=(
                            f"Route '{edge_name}' targets unknown step or terminal state '{target}'."
                        ),
                    )
                )
    return issues


def _check_failure_routes(definition: WorkflowDefinition) -> list[WorkflowLintIssue]:
    """Fail closed if any failure, blocking, timeout, or cancel edge routes to COMPLETED."""
    issues: list[WorkflowLintIssue] = []
    completed = TerminalState.COMPLETED.value
    for step in definition.steps:
        for edge_name, target in step.routes():
            if edge_name in _NON_SUCCESS_EDGES and target == completed:
                issues.append(
                    WorkflowLintIssue(
                        code="INVALID_FAILURE_ROUTE",
                        path=f"steps[{step.step_id}].{edge_name}",
                        message=(
                            f"Non-success route '{edge_name}' must not target terminal state '{completed}'."
                        ),
                    )
                )
    return issues


def _check_budget_consistency(definition: WorkflowDefinition) -> list[WorkflowLintIssue]:
    """Ensure local step retry/timeout budgets never exceed overall workflow budgets."""
    issues: list[WorkflowLintIssue] = []
    budgets = definition.budgets
    for step in definition.steps:
        if isinstance(step, TaskStep) and step.max_attempts > budgets.max_total_attempts:
            issues.append(
                WorkflowLintIssue(
                    code="STEP_BUDGET_EXCEEDS_WORKFLOW_BUDGET",
                    path=f"steps[{step.step_id}].max_attempts",
                    message=(
                        f"Task step max_attempts ({step.max_attempts}) exceeds "
                        f"budgets.max_total_attempts ({budgets.max_total_attempts})."
                    ),
                )
            )
        elif isinstance(step, WaitStep) and step.timeout_seconds > budgets.max_wall_time_seconds:
            issues.append(
                WorkflowLintIssue(
                    code="STEP_BUDGET_EXCEEDS_WORKFLOW_BUDGET",
                    path=f"steps[{step.step_id}].timeout_seconds",
                    message=(
                        f"Wait step timeout_seconds ({step.timeout_seconds}) exceeds "
                        f"budgets.max_wall_time_seconds ({budgets.max_wall_time_seconds})."
                    ),
                )
            )
    return issues


def _check_reachability_and_completion(
    definition: WorkflowDefinition,
    step_map: dict[str, WorkflowStep],
) -> list[WorkflowLintIssue]:
    if definition.entry_step not in step_map:
        return []

    # 1. General reachability over all declared edges (for orphan step detection)
    visited_steps: set[str] = {definition.entry_step}
    queue: deque[str] = deque([definition.entry_step])
    while queue:
        current_id = queue.popleft()
        for _, target in step_map[current_id].routes():
            if target in step_map and target not in visited_steps:
                visited_steps.add(target)
                queue.append(target)

    # 2. Completion reachability strictly excluding blocking/timeout/cancel edges
    #    and never counting a direct non-success edge targeting COMPLETED.
    completed = TerminalState.COMPLETED.value
    can_reach_completed = False
    safe_visited: set[str] = {definition.entry_step}
    safe_queue: deque[str] = deque([definition.entry_step])
    while safe_queue:
        current_id = safe_queue.popleft()
        for edge_name, target in step_map[current_id].routes():
            if edge_name in _BLOCKING_OR_CANCEL_EDGES:
                continue
            if target == completed:
                if edge_name not in _NON_SUCCESS_EDGES:
                    can_reach_completed = True
            elif target in step_map and target not in safe_visited:
                safe_visited.add(target)
                safe_queue.append(target)

    issues: list[WorkflowLintIssue] = []
    for step_id in sorted(set(step_map.keys()) - visited_steps):
        issues.append(
            WorkflowLintIssue(
                code="UNREACHABLE_STEP",
                path=f"steps[{step_id}]",
                message=f"Step '{step_id}' is unreachable from entry_step '{definition.entry_step}'.",
            )
        )

    if not can_reach_completed:
        issues.append(
            WorkflowLintIssue(
                code="NO_PATH_TO_COMPLETED",
                path="steps",
                message=(
                    f"No non-blocking route path from entry_step '{definition.entry_step}' "
                    f"can reach terminal state '{completed}'."
                ),
            )
        )
    return issues


def _check_cycle_safety(
    definition: WorkflowDefinition,
    step_map: dict[str, WorkflowStep],
) -> list[WorkflowLintIssue]:
    """Fail closed on cycles containing zero task steps when budgets.max_back_edges == 0."""
    if definition.budgets.max_back_edges > 0:
        return []

    # Build induced subgraph of non-task steps (gate / wait). Any cycle inside this
    # subgraph (including self-loops) has no task max_attempts bound and zero back-edge budget.
    non_task_ids = sorted(
        step_id for step_id, step in step_map.items() if not isinstance(step, TaskStep)
    )
    non_task_set = set(non_task_ids)
    adjacency: dict[str, tuple[str, ...]] = {}
    for step_id in non_task_ids:
        targets = sorted(
            {target for _, target in step_map[step_id].routes() if target in non_task_set}
        )
        adjacency[step_id] = tuple(targets)

    issues: list[WorkflowLintIssue] = []
    for scc in _tarjan_sccs(non_task_ids, adjacency):
        has_cycle = len(scc) > 1 or (len(scc) == 1 and scc[0] in adjacency[scc[0]])
        if has_cycle:
            cycle_desc = " -> ".join(scc)
            issues.append(
                WorkflowLintIssue(
                    code="UNBOUNDED_CYCLE",
                    path=f"steps[{scc[0]}]",
                    message=(
                        f"Unbounded non-task cycle ({cycle_desc}) detected with "
                        "budgets.max_back_edges=0; add a task step or set max_back_edges > 0."
                    ),
                )
            )
    return issues


def _tarjan_sccs(
    nodes: list[str],
    adjacency: dict[str, tuple[str, ...]],
) -> list[tuple[str, ...]]:
    """Deterministic Tarjan strongly connected components in O(V + E)."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[tuple[str, ...]] = []

    def _strongconnect(node: str) -> None:
        nonlocal index_counter
        indices[node] = index_counter
        lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)

        for nxt in adjacency.get(node, ()):
            if nxt not in indices:
                _strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])

        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            sccs.append(tuple(sorted(component)))

    for node in nodes:
        if node not in indices:
            _strongconnect(node)

    return sorted(sccs)


def _check_allowed_check_ids(
    definition: WorkflowDefinition,
    allowed_check_ids: AbstractSet[str],
) -> list[WorkflowLintIssue]:
    issues: list[WorkflowLintIssue] = []
    for step in definition.steps:
        if isinstance(step, TaskStep):
            field_name, check_ids = "exit_checks", step.exit_checks
        elif isinstance(step, GateStep):
            field_name, check_ids = "checks", step.checks
        else:
            continue
        for check_id in check_ids:
            if check_id not in allowed_check_ids:
                issues.append(
                    WorkflowLintIssue(
                        code="UNKNOWN_CHECK_ID",
                        path=f"steps[{step.step_id}].{field_name}",
                        message=(
                            f"Unknown check ID '{check_id}' is not registered in allowed checks."
                        ),
                    )
                )
    return issues
