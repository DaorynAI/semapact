"""CLI command adapters for `semapact workflow list-profiles`, `lint`, and `render` (#132)."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from typing import Any, cast

from semapact.application.models.workflow import WorkflowLintOutcome
from semapact.application.services.workflow import WorkflowService
from semapact.exceptions import ValidationError
from semapact.interfaces.outcomes import ProcessOutcome
from semapact.workflow.renderer import RenderFormat


@dataclass(frozen=True, slots=True)
class WorkflowCommandResult:
    """Rendered CLI output plus its standardized semantic process outcome."""

    output: str
    outcome: ProcessOutcome


def _resolve_source_mode(args: argparse.Namespace) -> str:
    profile = getattr(args, "profile", None)
    git_ref = getattr(args, "git_ref", None)
    file_path = getattr(args, "file", None)
    rel_path = getattr(args, "path", None)
    repo_root = getattr(args, "repo_root", None)

    provided = [
        name
        for name, val in (("--profile", profile), ("--git-ref", git_ref), ("--file", file_path))
        if val
    ]
    if len(provided) != 1:
        raise ValidationError(
            "Specify exactly one workflow source: --profile <name>, "
            "--git-ref <ref> --path <relpath>, or --file <path>."
        )
    mode = provided[0]
    if mode == "--git-ref":
        if not rel_path:
            raise ValidationError("--git-ref requires --path <relpath>.")
    else:
        if rel_path:
            raise ValidationError("--path can only be used together with --git-ref.")
        if repo_root is not None:
            raise ValidationError("--repo-root can only be used together with --git-ref.")
    return mode


def run_workflow_list_profiles(args: argparse.Namespace) -> WorkflowCommandResult:
    """List allowlisted built-in workflow profiles in deterministic order."""
    service = WorkflowService()
    summaries = service.list_profiles()
    output_format = str(getattr(args, "output", "text") or "text")
    if output_format == "json":
        payload = {
            "profiles": [
                {
                    "profile_name": item.profile_name,
                    "workflow_id": item.workflow_id,
                    "version": item.version,
                    "description": item.description,
                    "source_ref": item.source_ref,
                    "canonical_digest": item.canonical_digest,
                }
                for item in summaries
            ]
        }
        rendered = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True)
    else:
        lines = ["Built-in trusted workflow profiles:"]
        for item in summaries:
            lines.append(
                f"  - {item.profile_name} (v{item.version}) [{item.canonical_digest}] - {item.description}"
            )
        rendered = "\n".join(lines)
    return WorkflowCommandResult(output=rendered, outcome=ProcessOutcome.SUCCESS)


def run_workflow_lint(args: argparse.Namespace) -> WorkflowCommandResult:
    """Lint a trusted workflow profile, protected Git revision, or offline YAML file."""
    mode = _resolve_source_mode(args)
    service = WorkflowService()
    if mode == "--profile":
        lint_outcome = service.lint_profile(str(args.profile))
    elif mode == "--git-ref":
        repo_root = str(getattr(args, "repo_root", None) or ".")
        lint_outcome = service.lint_git_ref(repo_root, str(args.git_ref), str(args.path))
    else:
        lint_outcome = service.lint_file(str(args.file))

    output_format = str(getattr(args, "output", "text") or "text")
    rendered = (
        _render_lint_json(lint_outcome)
        if output_format == "json"
        else _render_lint_text(lint_outcome)
    )
    outcome = (
        ProcessOutcome.SUCCESS
        if lint_outcome.report.valid
        else ProcessOutcome.VALIDATION_FAILED
    )
    return WorkflowCommandResult(output=rendered, outcome=outcome)


def run_workflow_render(args: argparse.Namespace) -> WorkflowCommandResult:
    """Validate and deterministically render a workflow as text, JSON, or Mermaid."""
    mode = _resolve_source_mode(args)
    raw_fmt = str(getattr(args, "format", "text") or "text")
    if raw_fmt not in {"text", "json", "mermaid"}:
        raise ValidationError(f"Unsupported render format: {raw_fmt!r}")
    render_fmt = cast(RenderFormat, raw_fmt)

    service = WorkflowService()
    if mode == "--profile":
        rendered = service.render_profile(str(args.profile), output_format=render_fmt)
    elif mode == "--git-ref":
        repo_root = str(getattr(args, "repo_root", None) or ".")
        rendered = service.render_git_ref(
            repo_root, str(args.git_ref), str(args.path), output_format=render_fmt
        )
    else:
        rendered = service.render_file(str(args.file), output_format=render_fmt)

    return WorkflowCommandResult(output=rendered, outcome=ProcessOutcome.SUCCESS)


def _render_lint_json(lint_outcome: WorkflowLintOutcome) -> str:
    pinned_block: dict[str, Any] | None = None
    if lint_outcome.pinned is not None:
        pinned_block = {
            "source_kind": lint_outcome.pinned.source_kind,
            "source_ref": lint_outcome.pinned.source_ref,
            "resolved_commit_sha": lint_outcome.pinned.resolved_commit_sha,
            "content_sha256": lint_outcome.pinned.content_sha256,
        }
    payload = {
        "valid": lint_outcome.report.valid,
        "workflow_id": lint_outcome.report.workflow_id,
        "canonical_digest": lint_outcome.report.canonical_digest,
        "source": lint_outcome.source_label,
        "pinned": pinned_block,
        "issues": [issue.model_dump(mode="json") for issue in lint_outcome.report.issues],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True)


def _render_lint_text(lint_outcome: WorkflowLintOutcome) -> str:
    status = "VALID" if lint_outcome.report.valid else "INVALID"
    lines = [
        f"Workflow lint: {status}",
        f"Source: {lint_outcome.source_label}",
    ]
    if lint_outcome.report.workflow_id:
        lines.append(f"Workflow ID: {lint_outcome.report.workflow_id}")
    if lint_outcome.report.canonical_digest:
        lines.append(f"Canonical digest: {lint_outcome.report.canonical_digest}")
    if lint_outcome.report.issues:
        lines.append("Issues:")
        for issue in lint_outcome.report.issues:
            lines.append(f"  - [{issue.severity.upper()}] {issue.code} ({issue.path}): {issue.message}")
    else:
        lines.append("Issues: none")
    return "\n".join(lines)
