"""Typed application DTOs for contract and repository validation results."""

from __future__ import annotations

from dataclasses import dataclass

from semapact.core.validator import ValidationIssue


@dataclass(frozen=True, slots=True)
class FileValidationResult:
    """Validation result for one contract file."""

    path: str
    valid: bool
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def error_count(self) -> int:
        return sum(1 for issue in self.issues if issue.is_error)

    @property
    def warning_count(self) -> int:
        return sum(1 for issue in self.issues if issue.is_warning)


@dataclass(frozen=True, slots=True)
class RepositoryValidationResult:
    """Aggregated validation report across files and repository-level hooks."""

    files: tuple[FileValidationResult, ...] = ()
    repo_issues: tuple[ValidationIssue, ...] = ()
    strict: bool = False

    @property
    def error_count(self) -> int:
        file_errors = sum(item.error_count for item in self.files)
        repo_errors = sum(1 for issue in self.repo_issues if issue.is_error)
        return file_errors + repo_errors

    @property
    def warning_count(self) -> int:
        file_warnings = sum(item.warning_count for item in self.files)
        repo_warnings = sum(1 for issue in self.repo_issues if issue.is_warning)
        return file_warnings + repo_warnings

    @property
    def valid(self) -> bool:
        if self.error_count > 0:
            return False
        if self.strict and self.warning_count > 0:
            return False
        return all(item.valid for item in self.files)
