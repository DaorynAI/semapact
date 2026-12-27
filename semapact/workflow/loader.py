"""Anti-tampering TrustedWorkflowLoader and offline PR workflow lint helper (#132).

Security invariant: mutable agent worktree edits MUST have zero effect on any
``PinnedWorkflow``. Trusted loading is restricted strictly to:
1. Allowlisted built-in installed profiles loaded via ``importlib.resources``.
2. Exact protected Git revisions verified and read strictly via ``git cat-file blob <sha>:<path>``.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.resources
import os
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
    "refs/remotes/origin/main",
    "refs/heads/main",
)
_SHORT_PROTECTED_REF_ALIASES: Final[dict[str, str]] = {
    "origin/main": "refs/remotes/origin/main",
}
DEFAULT_GIT_TIMEOUT_SECONDS: Final[float] = 15.0
MAX_WORKFLOW_BYTES: Final[int] = 1024 * 1024  # 1 MiB cap for workflow blobs/files

_SANITIZED_GIT_ENV_VARS: Final[frozenset[str]] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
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


def _canonicalize_protected_allowlist_ref(ref: str) -> str:
    cleaned = _validate_protected_ref_syntax(ref)
    canonical = _SHORT_PROTECTED_REF_ALIASES.get(cleaned, cleaned)
    if not canonical.startswith("refs/"):
        raise ValidationError(
            f"Protected Git ref allowlist entry must be fully qualified ('refs/...'): {ref!r}"
        )
    return canonical


def _git_executable() -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        raise ValidationError("git executable is required to load protected Git workflows")
    return git_bin


def _sanitized_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SANITIZED_GIT_ENV_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git_bytes(
    repo_root: Path,
    args: Sequence[str],
    *,
    timeout: float = DEFAULT_GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[bytes]:
    git_bin = _git_executable()
    try:
        return subprocess.run(  # noqa: S603
            [git_bin, "-C", str(repo_root), *args],
            capture_output=True,
            check=False,
            env=_sanitized_git_env(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidationError(
            f"Git command timed out after {timeout:.0f}s while reading protected workflow"
        ) from exc
    except OSError as exc:
        raise ValidationError(
            f"Git command execution failed: {redact_text(str(exc), max_chars=200)}"
        ) from exc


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
        file_size = file_path.stat().st_size
        if file_size > MAX_WORKFLOW_BYTES:
            return None, WorkflowLintReport(
                valid=False,
                issues=(
                    WorkflowLintIssue(
                        code="WORKFLOW_FILE_TOO_LARGE",
                        path=str(file_path),
                        message=(
                            f"Workflow file size ({file_size} bytes) exceeds "
                            f"size limit ({MAX_WORKFLOW_BYTES} bytes)."
                        ),
                    ),
                ),
            )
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
        canonical_refs: list[str] = []
        seen: set[str] = set()
        for ref in protected_ref_allowlist:
            canonical = _canonicalize_protected_allowlist_ref(ref)
            if canonical not in seen:
                seen.add(canonical)
                canonical_refs.append(canonical)
        if not canonical_refs:
            raise ValidationError("protected_ref_allowlist must not be empty")
        self._allowed_check_ids = (
            frozenset(allowed_check_ids) if allowed_check_ids is not None else None
        )
        self._protected_ref_allowlist = tuple(canonical_refs)

    @property
    def protected_ref_allowlist(self) -> tuple[str, ...]:
        """Return configured canonicalized allowlisted protected Git refs."""
        return self._protected_ref_allowlist

    def _read_installed_profile_bytes(self, profile_name: str) -> tuple[str, bytes, str]:
        cleaned = _validate_profile_name(profile_name)
        filename = INSTALLED_PROFILES[cleaned]
        resource = importlib.resources.files("semapact.workflow.profiles").joinpath(filename)
        try:
            raw_bytes = resource.read_bytes()
        except OSError as exc:
            raise ValidationError(
                f"Failed to read bundled workflow profile '{cleaned}': {exc}"
            ) from exc
        if len(raw_bytes) > MAX_WORKFLOW_BYTES:
            raise ValidationError(
                f"Bundled workflow profile '{cleaned}' exceeds size limit ({MAX_WORKFLOW_BYTES} bytes)"
            )
        tool_version = _resolve_semapact_version()
        source_ref = f"profile:{cleaned}@{tool_version}"
        return cleaned, raw_bytes, source_ref

    def load_installed_profile(self, profile_name: str) -> PinnedWorkflow:
        """Load and validate an allowlisted bundled profile via importlib.resources."""
        cleaned, raw_bytes, source_ref = self._read_installed_profile_bytes(profile_name)
        definition = self._parse_and_require_valid(raw_bytes, source_desc=f"profile:{cleaned}")
        return PinnedWorkflow(
            definition=definition,
            source_kind="installed_profile",
            source_ref=source_ref,
            resolved_commit_sha=None,
            content_sha256=_sha256_bytes(raw_bytes),
            canonical_digest=definition.canonical_digest(),
        )

    def lint_installed_profile(
        self, profile_name: str
    ) -> tuple[PinnedWorkflow | None, WorkflowDefinition | None, WorkflowLintReport, str]:
        """Read allowlisted bundled profile once and return structured lint outcome."""
        _, raw_bytes, source_ref = self._read_installed_profile_bytes(profile_name)
        definition, report = parse_workflow_bytes(
            raw_bytes, allowed_check_ids=self._allowed_check_ids
        )
        if definition is None or not report.valid:
            return None, definition, report, source_ref
        pinned = PinnedWorkflow(
            definition=definition,
            source_kind="installed_profile",
            source_ref=source_ref,
            resolved_commit_sha=None,
            content_sha256=_sha256_bytes(raw_bytes),
            canonical_digest=definition.canonical_digest(),
        )
        return pinned, definition, report, source_ref

    def load_from_protected_git_ref(
        self,
        repo_root: str | Path,
        protected_ref: str,
        workflow_path: str,
    ) -> PinnedWorkflow:
        """Resolve an allowlisted protected Git ref and read bytes strictly via git cat-file blob."""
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
        """Resolve protected Git ref, read blob via git cat-file, and return structured lint outcome."""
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
        obj_spec = f"{resolved_sha}:{rel_path}"

        type_proc = _run_git_bytes(repo, ["cat-file", "-t", obj_spec])
        if type_proc.returncode != 0:
            err = redact_text(type_proc.stderr.decode("utf-8", errors="replace"), max_chars=240)
            raise ValidationError(
                f"Unable to inspect workflow '{rel_path}' in protected commit {resolved_sha}: {err}"
            )
        obj_type = type_proc.stdout.decode("utf-8", errors="replace").strip()
        if obj_type != "blob":
            raise ValidationError(
                f"Protected Git object '{obj_spec}' must be a Git blob, got {obj_type!r}"
            )

        size_proc = _run_git_bytes(repo, ["cat-file", "-s", obj_spec])
        if size_proc.returncode != 0:
            err = redact_text(size_proc.stderr.decode("utf-8", errors="replace"), max_chars=240)
            raise ValidationError(
                f"Unable to determine blob size for '{obj_spec}': {err}"
            )
        try:
            blob_size = int(size_proc.stdout.decode("utf-8", errors="replace").strip())
        except ValueError as exc:
            raise ValidationError(f"Git returned invalid blob size for '{obj_spec}'") from exc
        if blob_size > MAX_WORKFLOW_BYTES:
            raise ValidationError(
                f"Protected workflow blob '{obj_spec}' ({blob_size} bytes) exceeds "
                f"size limit ({MAX_WORKFLOW_BYTES} bytes)"
            )

        blob_proc = _run_git_bytes(repo, ["cat-file", "blob", obj_spec])
        if blob_proc.returncode != 0:
            err = redact_text(blob_proc.stderr.decode("utf-8", errors="replace"), max_chars=240)
            raise ValidationError(
                f"Unable to read workflow blob '{rel_path}' from protected commit {resolved_sha}: {err}"
            )
        raw_bytes = blob_proc.stdout
        if len(raw_bytes) > MAX_WORKFLOW_BYTES:
            raise ValidationError(
                f"Protected workflow blob '{obj_spec}' exceeds size limit ({MAX_WORKFLOW_BYTES} bytes)"
            )
        return resolved_sha, rel_path, raw_bytes

    def _resolve_and_verify_protected_commit(self, repo: Path, ref: str) -> str:
        canonical_ref = _SHORT_PROTECTED_REF_ALIASES.get(ref, ref)
        if canonical_ref in self._protected_ref_allowlist:
            return self._rev_parse_commit(repo, canonical_ref)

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
