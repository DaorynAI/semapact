"""Application service for multi-file and repository-level contract validation."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from open_data_contract_standard.model import OpenDataContractStandard

from semapact.application.models.validation import (
    FileValidationResult,
    RepositoryValidationResult,
)
from semapact.application.services.repository_classification import matches_path_filters
from semapact.core.loader import parse_contract_text
from semapact.core.plugin_registry import PluginRegistry
from semapact.core.validator import (
    ContractValidator,
    ValidationIssue,
    coerce_plugin_validation_issues,
)
from semapact.exceptions import ValidationError
from semapact.utils.yaml_utils import list_yaml_documents


def validate_paths(
    paths: Sequence[str | Path],
    *,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    strict: bool = False,
) -> RepositoryValidationResult:
    """Validate one or more contract files/directories and run `on_validate_repo` hooks."""
    if not paths:
        raise ValidationError("Provide at least one contract file or directory path to validate")

    discovered = _discover_contract_files(paths, include=include, exclude=exclude)
    if not discovered:
        raise ValidationError("No contract files matched the provided paths and filters")

    validator = ContractValidator()
    file_results: list[FileValidationResult] = []
    parsed_contracts: dict[str, OpenDataContractStandard] = {}

    for display_path, resolved_file in discovered:
        try:
            contract_text = resolved_file.read_text(encoding="utf-8")
            contract = parse_contract_text(contract_text, source_label=display_path)
        except (OSError, UnicodeDecodeError, ValidationError) as exc:
            file_results.append(
                FileValidationResult(
                    path=display_path,
                    valid=False,
                    issues=(
                        ValidationIssue(
                            path=display_path,
                            message=str(exc),
                            severity="error",
                        ),
                    ),
                )
            )
            continue

        report = validator.validate(contract, path=display_path)
        file_valid = report.valid and (
            not strict or not any(issue.is_warning for issue in report.issues)
        )
        file_results.append(
            FileValidationResult(
                path=display_path,
                valid=file_valid,
                issues=tuple(report.issues),
            )
        )
        parsed_contracts[display_path] = contract

    # Cross-contract repository validation hook (isolated per plugin via isolate_args=True)
    raw_repo_issues = PluginRegistry.collect_hook(
        "on_validate_repo",
        parsed_contracts,
        isolate_args=True,
    )
    repo_issues = coerce_plugin_validation_issues("on_validate_repo", raw_repo_issues)

    return RepositoryValidationResult(
        files=tuple(file_results),
        repo_issues=tuple(repo_issues),
        strict=strict,
    )


def _discover_contract_files(
    paths: Sequence[str | Path],
    *,
    include: Sequence[str],
    exclude: Sequence[str],
) -> list[tuple[str, Path]]:
    """Expand files/directories into deduplicated, sorted `(display_path, resolved_path)` pairs."""
    by_resolved: dict[Path, str] = {}
    for raw in paths:
        candidate = Path(raw).expanduser()
        resolved = candidate.resolve()
        if not resolved.exists():
            raise ValidationError(f"Validation path does not exist: {raw}")

        if resolved.is_file():
            display = candidate.as_posix()
            if (include or exclude) and not matches_path_filters(
                display, include=include, exclude=exclude
            ):
                continue
            by_resolved.setdefault(resolved, display)
            continue

        for doc_str in list_yaml_documents(resolved):
            doc_path = Path(doc_str).resolve()
            rel_posix = doc_path.relative_to(resolved).as_posix()
            if not matches_path_filters(rel_posix, include=include, exclude=exclude):
                continue
            display = (candidate / rel_posix).as_posix()
            by_resolved.setdefault(doc_path, display)

    return sorted(
        ((display, resolved) for resolved, display in by_resolved.items()),
        key=lambda item: item[0],
    )
