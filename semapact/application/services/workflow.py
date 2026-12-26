"""Application facade coordinating trusted workflow loading, linting, and rendering (#132)."""

from __future__ import annotations

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path

from semapact.application.models.workflow import (
    WorkflowLintOutcome,
    WorkflowProfileSummary,
)
from semapact.application.services.builtin_checks import BUILTIN_CHECK_IDS
from semapact.exceptions import ValidationError
from semapact.workflow import (
    DEFAULT_PROTECTED_REFS,
    PinnedWorkflow,
    RenderFormat,
    TrustedWorkflowLoader,
    lint_workflow,
    lint_workflow_file,
    list_installed_profiles,
    render_workflow,
)


class WorkflowService:
    """Thin application service binding domain workflow validation to BUILTIN_CHECK_IDS."""

    def __init__(
        self,
        *,
        allowed_check_ids: AbstractSet[str] | None = None,
        protected_ref_allowlist: Sequence[str] = DEFAULT_PROTECTED_REFS,
    ) -> None:
        self._allowed_check_ids: frozenset[str] = (
            frozenset(BUILTIN_CHECK_IDS)
            if allowed_check_ids is None
            else frozenset(allowed_check_ids)
        )
        self._loader = TrustedWorkflowLoader(
            allowed_check_ids=self._allowed_check_ids,
            protected_ref_allowlist=protected_ref_allowlist,
        )

    @property
    def allowed_check_ids(self) -> frozenset[str]:
        """Return the effective allowlist of valid check IDs."""
        return self._allowed_check_ids

    def list_profiles(self) -> tuple[WorkflowProfileSummary, ...]:
        """List all bundled allowlisted workflow profiles in deterministic sorted order."""
        summaries: list[WorkflowProfileSummary] = []
        for profile_name in list_installed_profiles():
            pinned = self._loader.load_installed_profile(profile_name)
            summaries.append(
                WorkflowProfileSummary(
                    profile_name=profile_name,
                    workflow_id=pinned.definition.workflow_id,
                    version=pinned.definition.version,
                    description=pinned.definition.description,
                    source_ref=pinned.source_ref,
                    canonical_digest=pinned.canonical_digest,
                )
            )
        return tuple(summaries)

    def load_profile(self, profile_name: str) -> PinnedWorkflow:
        """Load and validate one allowlisted bundled workflow profile."""
        return self._loader.load_installed_profile(profile_name)

    def load_from_protected_git_ref(
        self,
        repo_root: str | Path,
        protected_ref: str,
        workflow_path: str,
    ) -> PinnedWorkflow:
        """Load and pin one workflow strictly from an allowlisted protected Git ref."""
        return self._loader.load_from_protected_git_ref(
            repo_root,
            protected_ref,
            workflow_path,
        )

    def lint_profile(self, profile_name: str) -> WorkflowLintOutcome:
        """Load and lint one allowlisted installed profile."""
        pinned = self.load_profile(profile_name)
        report = lint_workflow(
            pinned.definition,
            allowed_check_ids=self._allowed_check_ids,
        )
        return WorkflowLintOutcome(
            report=report,
            pinned=pinned,
            definition=pinned.definition,
            source_label=pinned.source_ref,
        )

    def lint_git_ref(
        self,
        repo_root: str | Path,
        protected_ref: str,
        workflow_path: str,
    ) -> WorkflowLintOutcome:
        """Load and lint one workflow strictly from a protected Git revision."""
        pinned, definition, report, source_ref = self._loader.lint_protected_git_ref(
            repo_root, protected_ref, workflow_path
        )
        return WorkflowLintOutcome(
            report=report,
            pinned=pinned,
            definition=definition,
            source_label=source_ref,
        )

    def lint_file(self, path: str | Path) -> WorkflowLintOutcome:
        """Offline PR lint for a local YAML workflow file (never returns a PinnedWorkflow)."""
        definition, report = lint_workflow_file(
            path,
            allowed_check_ids=self._allowed_check_ids,
        )
        return WorkflowLintOutcome(
            report=report,
            pinned=None,
            definition=definition,
            source_label=str(path),
        )

    def render_profile(
        self,
        profile_name: str,
        *,
        output_format: RenderFormat = "text",
    ) -> str:
        """Load, validate, and deterministically render an installed profile."""
        pinned = self.load_profile(profile_name)
        return render_workflow(pinned, output_format=output_format)

    def render_git_ref(
        self,
        repo_root: str | Path,
        protected_ref: str,
        workflow_path: str,
        *,
        output_format: RenderFormat = "text",
    ) -> str:
        """Load, validate, and deterministically render a protected Git workflow."""
        pinned = self.load_from_protected_git_ref(repo_root, protected_ref, workflow_path)
        return render_workflow(pinned, output_format=output_format)

    def render_file(
        self,
        path: str | Path,
        *,
        output_format: RenderFormat = "text",
    ) -> str:
        """Validate and deterministically render an offline workflow file."""
        outcome = self.lint_file(path)
        if not outcome.report.valid or outcome.definition is None:
            summary = "; ".join(
                f"{issue.code}({issue.path}): {issue.message}"
                for issue in outcome.report.issues[:5]
            )
            raise ValidationError(f"Workflow file '{path}' failed lint: {summary}")
        return render_workflow(outcome.definition, output_format=output_format)
