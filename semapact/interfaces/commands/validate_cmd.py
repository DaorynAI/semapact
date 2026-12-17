"""CLI adapter for `semapact validate`."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from typing import Any

from semapact.application.models.validation import RepositoryValidationResult
from semapact.application.services.repository_validation import validate_paths
from semapact.core.validator import ValidationIssue
from semapact.interfaces.outcomes import ProcessOutcome


@dataclass(frozen=True, slots=True)
class ValidateCommandResult:
    """Rendered CLI output plus its semantic process outcome."""

    output: str
    outcome: ProcessOutcome


def run_validate(args: argparse.Namespace) -> ValidateCommandResult:
    """Validate one or more contract files or directories."""
    result = validate_paths(
        paths=tuple(getattr(args, "paths", ()) or ()),
        include=tuple(getattr(args, "include", None) or ()),
        exclude=tuple(getattr(args, "exclude", None) or ()),
        strict=bool(getattr(args, "strict", False)),
    )
    output_format = str(getattr(args, "format", "text") or "text")
    rendered = (
        _render_json(result) if output_format == "json" else _render_text(result)
    )
    outcome = ProcessOutcome.SUCCESS if result.valid else ProcessOutcome.VALIDATION_FAILED
    return ValidateCommandResult(output=rendered, outcome=outcome)


def _issue_to_dict(issue: ValidationIssue) -> dict[str, str]:
    return {
        "path": issue.path,
        "message": issue.message,
        "severity": issue.severity,
    }


def _render_json(result: RepositoryValidationResult) -> str:
    payload: dict[str, Any] = {
        "valid": result.valid,
        "strict": result.strict,
        "summary": {
            "filesChecked": len(result.files),
            "errors": result.error_count,
            "warnings": result.warning_count,
        },
        "files": [
            {
                "path": item.path,
                "valid": item.valid,
                "issues": [_issue_to_dict(issue) for issue in item.issues],
            }
            for item in result.files
        ],
        "repoIssues": [_issue_to_dict(issue) for issue in result.repo_issues],
    }
    return json.dumps(payload, indent=2, sort_keys=True)


def _render_text(result: RepositoryValidationResult) -> str:
    lines: list[str] = []
    for item in result.files:
        status_label = "OK" if item.valid else "FAILED"
        lines.append(f"[{status_label}] {item.path}")
        for issue in item.issues:
            lines.append(f"  - [{issue.severity.upper()}] {issue.path}: {issue.message}")

    if result.repo_issues:
        lines.append("[REPO ISSUES]")
        for issue in result.repo_issues:
            lines.append(f"  - [{issue.severity.upper()}] {issue.path}: {issue.message}")

    verdict = "PASSED" if result.valid else "FAILED"
    lines.append(
        f"Validation {verdict}: {len(result.files)} file(s), "
        f"{result.error_count} error(s), {result.warning_count} warning(s)."
    )
    return "\n".join(lines)
