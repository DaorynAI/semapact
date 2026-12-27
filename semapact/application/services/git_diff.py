"""Read-only Git diff and revision content adapter for repository governance checks.

All commands executed by this module are strictly read-only (`rev-parse`,
`merge-base`, `diff`, `ls-files`, `show`) and never mutate the working tree,
index, or refs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from semapact.exceptions import ValidationError

GitChangeStatus = Literal["A", "M", "D", "T"]
_SUPPORTED_STATUSES: frozenset[str] = frozenset({"A", "M", "D", "T"})
_DEFAULT_GIT_TIMEOUT_SECONDS: float = 30.0
_SANITIZED_GIT_ENV_VARS: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)


@dataclass(frozen=True, slots=True)
class GitChangedFile:
    """One file changed relative to a Git base reference."""

    path: str
    status: GitChangeStatus


@dataclass(frozen=True, slots=True)
class GitBaseTarget:
    """Pre-resolved read-only Git repository root and effective base commit."""

    toplevel: Path
    base_ref: str
    commit_sha: str


def normalize_repo_path(path: str) -> str:
    """Normalize a repository-relative path to canonical POSIX form."""
    normalized = path.replace("\\", "/").lstrip("/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def resolve_git_toplevel(repository_root: str | Path) -> Path:
    """Resolve the canonical top-level directory of a Git repository."""
    root = Path(repository_root).expanduser().resolve()
    if not root.exists():
        raise ValidationError(f"Repository root does not exist: {root}")
    output = _run_git_text(root, ["rev-parse", "--show-toplevel"])
    toplevel = output.strip()
    if not toplevel:
        raise ValidationError(f"Unable to determine Git repository root for: {root}")
    return Path(toplevel).resolve()


def verify_git_ref(repository_root: str | Path, base_ref: str) -> str:
    """Validate and resolve a Git reference to a commit SHA (fail-closed)."""
    toplevel = resolve_git_toplevel(repository_root)
    return _verify_ref_in_toplevel(toplevel, base_ref)


def resolve_git_base_target(repository_root: str | Path, base_ref: str) -> GitBaseTarget:
    """Resolve repository root and effective PR merge-base commit once (O(1)).

    Uses `git merge-base <base_ref> HEAD` so that when `base_ref` (e.g. `origin/main`)
    advances ahead of a PR branch, only changes introduced by the PR/working tree
    are evaluated. Falls back to the resolved `base_ref` commit when no common
    ancestor exists (e.g. shallow clone or unrelated history).
    """
    toplevel = resolve_git_toplevel(repository_root)
    ref_commit = _verify_ref_in_toplevel(toplevel, base_ref)
    effective_commit = _resolve_merge_base(toplevel, ref_commit) or ref_commit
    return GitBaseTarget(
        toplevel=toplevel,
        base_ref=base_ref.strip(),
        commit_sha=effective_commit,
    )


def list_changed_files_against_ref(
    repository_root: str | Path,
    base_ref: str,
) -> list[GitChangedFile]:
    """List files added, modified, deleted, or untracked relative to `base_ref`."""
    target = resolve_git_base_target(repository_root, base_ref)
    return list_changed_files_for_target(target)


def list_changed_files_for_target(target: GitBaseTarget) -> list[GitChangedFile]:
    """List files changed relative to a pre-resolved `GitBaseTarget` in O(changes)."""
    diff_output = _run_git_text(
        target.toplevel,
        ["diff", "--name-status", "--no-renames", "-z", target.commit_sha],
    )
    by_path: dict[str, GitChangeStatus] = {}
    if diff_output:
        tokens = diff_output.split("\0")
        if tokens and tokens[-1] == "":
            tokens.pop()
        if len(tokens) % 2 != 0:
            raise ValidationError(
                f"Unexpected git diff --name-status -z output for ref {target.base_ref!r}"
            )
        for index in range(0, len(tokens), 2):
            raw_status = tokens[index]
            raw_path = tokens[index + 1]
            status_code = raw_status[:1]
            if status_code not in _SUPPORTED_STATUSES:
                continue
            normalized_path = normalize_repo_path(raw_path)
            if normalized_path:
                by_path[normalized_path] = status_code  # type: ignore[assignment]

    untracked_output = _run_git_text(
        target.toplevel,
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    if untracked_output:
        for raw_path in untracked_output.split("\0"):
            if not raw_path:
                continue
            normalized_path = normalize_repo_path(raw_path)
            if normalized_path and normalized_path not in by_path:
                by_path[normalized_path] = "A"

    return [
        GitChangedFile(path=path, status=by_path[path])
        for path in sorted(by_path)
    ]


def read_file_at_ref(
    repository_root: str | Path,
    base_ref: str,
    relative_path: str,
) -> str:
    """Read UTF-8 file contents at `<base_ref>:<relative_path>` via `git show`."""
    target = resolve_git_base_target(repository_root, base_ref)
    return read_file_for_target(target, relative_path)


def read_file_for_target(target: GitBaseTarget, relative_path: str) -> str:
    """Read UTF-8 file contents at `<target.commit_sha>:<relative_path>` via `git show`."""
    normalized_path = normalize_repo_path(relative_path)
    if not normalized_path:
        raise ValidationError("Relative path must be non-empty when reading from Git")
    return _run_git_text(target.toplevel, ["show", f"{target.commit_sha}:{normalized_path}"])


def _verify_ref_in_toplevel(toplevel: Path, base_ref: str) -> str:
    ref = base_ref.strip()
    if not ref:
        raise ValidationError("Git base reference must be a non-empty ref")
    if ref.startswith("-"):
        raise ValidationError(f"Invalid Git base reference: {base_ref!r}")
    output = _run_git_text(
        toplevel,
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
    )
    commit_sha = output.strip()
    if not commit_sha:
        raise ValidationError(f"Unable to resolve Git base reference: {base_ref!r}")
    return commit_sha


def _resolve_merge_base(toplevel: Path, ref_commit: str) -> str | None:
    proc = _run_git_raw(toplevel, ["merge-base", ref_commit, "HEAD"])
    if proc.returncode != 0:
        return None
    try:
        sha = proc.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return sha or None


def _run_git_text(cwd: Path, args: list[str]) -> str:
    proc = _run_git_raw(cwd, args)
    if proc.returncode != 0:
        detail = (
            proc.stderr.decode("utf-8", errors="replace")
            or proc.stdout.decode("utf-8", errors="replace")
        ).strip()
        raise ValidationError(
            f"Git command failed (`git {' '.join(args)}`): {detail or f'exit code {proc.returncode}'}"
        )
    try:
        return proc.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            f"Git output for `git {' '.join(args)}` is not valid UTF-8: {exc}"
        ) from exc


def _sanitized_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SANITIZED_GIT_ENV_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git_raw(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    git_executable = shutil.which("git")
    if not git_executable:
        raise ValidationError("Git executable not found on PATH")
    try:
        return subprocess.run(  # noqa: S603
            [git_executable, *args],
            cwd=str(cwd),
            capture_output=True,
            check=False,
            env=_sanitized_git_env(),
            timeout=_DEFAULT_GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidationError(
            f"Git command timed out after {_DEFAULT_GIT_TIMEOUT_SECONDS:.0f}s (`git {' '.join(args)}`)"
        ) from exc
