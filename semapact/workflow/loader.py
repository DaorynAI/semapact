"""Anti-tampering TrustedWorkflowLoader and offline PR workflow lint helper (#132).

Security invariant: mutable agent worktree edits MUST have zero effect on any
``PinnedWorkflow``. Trusted loading is restricted strictly to:
1. Allowlisted built-in installed profiles loaded via ``importlib.resources``.
2. Exact protected Git revisions read exclusively via ``git show <sha>:<path>``.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.resources
import re
import shutil
import subprocess
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Final

import yaml
from pydantic import ValidationError as PydanticValidationError

from semapact.exceptions import ValidationError
from semapact.verification.redaction import redact_text
from semapact.workflow.linter import lint_workflow
from semapact.workflow.models import (
    GIT_COMMIT_SHA_RE,
    PinnedWorkflow,
    WorkflowDefinition,
    WorkflowLintIssue,
    WorkflowLintReport,
)

DEFAULT_PROTECTED_REFS: Final[tuple[str, ...]] = (
    "origin/main",
    "refs/remotes/origin/main",
    "refs/heads/main",
)

INSTALLED_PROFILES: Final[dict[str, str]] = {
    "contract-delivery-v1": "contract_delivery_v1.yaml",
}

_PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_SAFE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_FORBIDDEN_REF_TOKENS: Final[tuple[str, ...]] = ("..", "~", "^", ":", "@{", "\\", "\x00")


def list_installed_profiles() -> tuple[str, ...]:
    """Return all allowlisted built-in workflow profile names in sorted order."""
    return tuple(sorted(INSTALLED_PROFILES.keys()))


def _resolve_semapact_version() -> str:
    try:
        return importlib.metadata.version("semapact")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.dev0"


def _sha256_bytes(raw: bytes) -> str:
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _validate_profile_name(profile_name: str) -> str:
    cleaned = str(profile_name or "").strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or not _PROFILE_NAME_RE.match(cleaned)
    ):
        raise ValidationError(f"Invalid installed workflow profile name: {profile_name!r}")
    if cleaned not in INSTALLED_PROFILES:
        available = ", ".join(list_installed_profiles())
        raise ValidationError(
            f"Unknown installed workflow profile {cleaned!r}; available profiles: {available}"
        )
    return cleaned


def _validate_workflow_relpath(workflow_path: str) -> str:
    cleaned = str(workflow_path or "").strip()
    if not cleaned:
        raise ValidationError("Workflow path must not be empty")
    if cleaned.startswith("/") or "\\" in cleaned or "\x00" in cleaned:
        raise ValidationError(
            f"Workflow path must be a repository-relative POSIX path: {workflow_path!r}"
        )
    parts = cleaned.split("/")
    if any(
        part in {"", ".", ".."}
        or part.startswith("-")
        or not _SAFE_PATH_SEGMENT_RE.match(part)
        for part in parts
    ):
        raise ValidationError(
            f"Workflow path contains forbidden traversal or unsafe segment: {workflow_path!r}"
        )
    if not cleaned.casefold().endswith((".yaml", ".yml")):
        raise ValidationError(
            f"Workflow path must end with .yaml or .yml: {workflow_path!r}"
        )
    return cleaned


def _validate_protected_ref_syntax(ref: str) -> str:
    cleaned = str(ref or "").strip()
    if not cleaned:
        raise ValidationError("Protected Git ref must not be empty")
    if cleaned.startswith("-") or any(ch.isspace() for ch in cleaned):
        raise ValidationError(f"Invalid Git ref syntax: {ref!r}")
    if any(tok in cleaned for tok in _FORBIDDEN_REF_TOKENS):
        raise ValidationError(f"Forbidden Git ref syntax: {ref!r}")
    return cleaned


def _git_executable() -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        raise ValidationError("git executable is required to load protected Git workflows")
    return git_bin


def _run_git_bytes(repo_root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    git_bin = _git_executable()
    return subprocess.run(  # noqa: S603
        [git_bin, "-C", str(repo_root), *args],
        capture_output=True,
        check=False,
    )


def parse_workflow_bytes(
    raw_bytes: bytes,
    *,
    allowed_check_ids: AbstractSet[str] | None = None,
) -> tuple[WorkflowDefinition | None, WorkflowLintReport]:
    """Decode UTF-8 YAML bytes, validate schema, and run structural linter without raising."""
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, WorkflowLintReport(
            valid=False,
            issues=(
                WorkflowLintIssue(
                    code="WORKFLOW_DECODE_ERROR",
                    path="workflow",
                    message=f"Workflow file is not valid UTF-8: {exc}",
                ),
            ),
        )

    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        return None, WorkflowLintReport(
            valid=False,
            issues=(
                WorkflowLintIssue(
                    code="WORKFLOW_YAML_ERROR",
                    path="workflow",
                    message=f"Malformed workflow YAML: {redact_text(str(exc), max_chars=240)}",
                ),
            ),
        )

    if not isinstance(parsed, dict):
        return None, WorkflowLintReport(
            valid=False,
            issues=(
                WorkflowLintIssue(
                    code="WORKFLOW_SCHEMA_ERROR",
                    path="workflow",
                    message="Workflow YAML root must be a mapping.",
                ),
            ),
        )

    try:
        definition = WorkflowDefinition.model_validate(parsed)
    except PydanticValidationError as exc:
        issues = tuple(
            sorted(
                (
                    WorkflowLintIssue(
                        code="WORKFLOW_SCHEMA_ERROR",
                        path=".".join(str(p) for p in err["loc"]) or "workflow",
                        message=str(err["msg"]),
                    )
                    for err in exc.errors()
                ),
                key=lambda i: (i.path, i.code, i.message),
            )
        )
        return None, WorkflowLintReport(valid=False, issues=issues)

    report = lint_workflow(definition, allowed_check_ids=allowed_check_ids)
    return definition, report


def lint_workflow_file(
    path: str | Path,
    *,
    allowed_check_ids: AbstractSet[str] | None = None,
) -> tuple[WorkflowDefinition | None, WorkflowLintReport]:
    """Offline PR linting helper for a local YAML file (never returns a PinnedWorkflow)."""
    file_path = Path(path)
    try:
        raw_bytes = file_path.read_bytes()
    except OSError as exc:
        return None, WorkflowLintReport(
            valid=False,
            issues=(
                WorkflowLintIssue(
                    code="WORKFLOW_FILE_READ_ERROR",
                    path=str(file_path),
                    message=f"Unable to read workflow file: {redact_text(str(exc), max_chars=240)}",
                ),
            ),
        )
    return parse_workflow_bytes(raw_bytes, allowed_check_ids=allowed_check_ids)


class TrustedWorkflowLoader:
    """Anti-tampering loader returning strictly pinned trusted workflows.

    Never reads workflow definitions from the mutable working tree or arbitrary
    local paths.
    """

    def __init__(
        self,
        *,
        allowed_check_ids: AbstractSet[str] | None = None,
        protected_ref_allowlist: Sequence[str] = DEFAULT_PROTECTED_REFS,
    ) -> None:
        cleaned_refs = tuple(
            _validate_protected_ref_syntax(ref) for ref in protected_ref_allowlist
        )
        if not cleaned_refs:
            raise ValidationError("protected_ref_allowlist must not be empty")
        self._allowed_check_ids = (
            frozenset(allowed_check_ids) if allowed_check_ids is not None else None
        )
        self._protected_ref_allowlist = cleaned_refs

    @property
    def protected_ref_allowlist(self) -> tuple[str, ...]:
        """Return configured allowlisted protected Git refs."""
        return self._protected_ref_allowlist

    def load_installed_profile(self, profile_name: str) -> PinnedWorkflow:
        """Load and validate an allowlisted bundled profile via importlib.resources."""
        cleaned = _validate_profile_name(profile_name)
        filename = INSTALLED_PROFILES[cleaned]
        resource = importlib.resources.files("semapact.workflow.profiles").joinpath(filename)
        try:
            raw_bytes = resource.read_bytes()
        except OSError as exc:
            raise ValidationError(
                f"Failed to read bundled workflow profile '{cleaned}': {exc}"
            ) from exc

        definition = self._parse_and_require_valid(raw_bytes, source_desc=f"profile:{cleaned}")
        tool_version = _resolve_semapact_version()
        return PinnedWorkflow(
            definition=definition,
            source_kind="installed_profile",
            source_ref=f"profile:{cleaned}@{tool_version}",
            resolved_commit_sha=None,
            content_sha256=_sha256_bytes(raw_bytes),
            canonical_digest=definition.canonical_digest(),
        )

    def load_from_protected_git_ref(
        self,
        repo_root: str | Path,
        protected_ref: str,
        workflow_path: str,
    ) -> PinnedWorkflow:
        """Resolve an allowlisted protected Git ref and read bytes strictly via git show."""
        resolved_sha, rel_path, raw_bytes = self._read_protected_git_bytes(
            repo_root, protected_ref, workflow_path
        )
        source_ref = f"git:{resolved_sha}:{rel_path}"
        definition = self._parse_and_require_valid(raw_bytes, source_desc=source_ref)
        return PinnedWorkflow(
            definition=definition,
            source_kind="protected_git_ref",
            source_ref=source_ref,
            resolved_commit_sha=resolved_sha,
            content_sha256=_sha256_bytes(raw_bytes),
            canonical_digest=definition.canonical_digest(),
        )

    def lint_protected_git_ref(
        self,
        repo_root: str | Path,
        protected_ref: str,
        workflow_path: str,
    ) -> tuple[PinnedWorkflow | None, WorkflowDefinition | None, WorkflowLintReport, str]:
        """Resolve protected Git ref, read via git show, and return structured lint outcome."""
        resolved_sha, rel_path, raw_bytes = self._read_protected_git_bytes(
            repo_root, protected_ref, workflow_path
        )
        source_ref = f"git:{resolved_sha}:{rel_path}"
        definition, report = parse_workflow_bytes(
            raw_bytes, allowed_check_ids=self._allowed_check_ids
        )
        if definition is None or not report.valid:
            return None, definition, report, source_ref
        pinned = PinnedWorkflow(
            definition=definition,
            source_kind="protected_git_ref",
            source_ref=source_ref,
            resolved_commit_sha=resolved_sha,
            content_sha256=_sha256_bytes(raw_bytes),
            canonical_digest=definition.canonical_digest(),
        )
        return pinned, definition, report, source_ref

    def _read_protected_git_bytes(
        self,
        repo_root: str | Path,
        protected_ref: str,
        workflow_path: str,
    ) -> tuple[str, str, bytes]:
        repo = Path(repo_root)
        if not repo.is_dir():
            raise ValidationError(f"Git repository root does not exist: {repo}")

        rel_path = _validate_workflow_relpath(workflow_path)
        cleaned_ref = _validate_protected_ref_syntax(protected_ref)
        resolved_sha = self._resolve_and_verify_protected_commit(repo, cleaned_ref)

        show_proc = _run_git_bytes(repo, ["show", f"{resolved_sha}:{rel_path}"])
        if show_proc.returncode != 0:
            err = redact_text(show_proc.stderr.decode("utf-8", errors="replace"), max_chars=240)
            raise ValidationError(
                f"Unable to read workflow '{rel_path}' from protected commit {resolved_sha}: {err}"
            )
        return resolved_sha, rel_path, show_proc.stdout

    def _resolve_and_verify_protected_commit(self, repo: Path, ref: str) -> str:
        if ref in self._protected_ref_allowlist:
            return self._rev_parse_commit(repo, ref)

        lowered = ref.lower()
        if GIT_COMMIT_SHA_RE.match(lowered):
            resolved = self._rev_parse_commit(repo, lowered)
            if not self._is_reachable_from_protected_ref(repo, resolved):
                raise ValidationError(
                    f"Commit '{resolved}' is not reachable from any allowlisted protected ref "
                    f"({', '.join(self._protected_ref_allowlist)})"
                )
            return resolved

        raise ValidationError(
            f"Ref '{ref}' is not in the protected ref allowlist "
            f"({', '.join(self._protected_ref_allowlist)})"
        )

    def _rev_parse_commit(self, repo: Path, ref: str) -> str:
        proc = _run_git_bytes(repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
        if proc.returncode != 0:
            err = redact_text(proc.stderr.decode("utf-8", errors="replace"), max_chars=200)
            raise ValidationError(f"Unable to resolve Git commit for ref '{ref}': {err}")
        resolved = proc.stdout.decode("utf-8", errors="replace").strip().lower()
        if not GIT_COMMIT_SHA_RE.match(resolved):
            raise ValidationError(f"Git returned non-canonical commit SHA for ref '{ref}'")
        return resolved

    def _is_reachable_from_protected_ref(self, repo: Path, commit_sha: str) -> bool:
        for allowed_ref in self._protected_ref_allowlist:
            proc = _run_git_bytes(repo, ["merge-base", "--is-ancestor", commit_sha, allowed_ref])
            if proc.returncode == 0:
                return True
        return False

    def _parse_and_require_valid(
        self, raw_bytes: bytes, *, source_desc: str
    ) -> WorkflowDefinition:
        definition, report = parse_workflow_bytes(
            raw_bytes, allowed_check_ids=self._allowed_check_ids
        )
        if definition is None or not report.valid:
            summary = "; ".join(f"{i.code}({i.path}): {i.message}" for i in report.issues[:5])
            raise ValidationError(f"Trusted workflow '{source_desc}' failed validation: {summary}")
        return definition
