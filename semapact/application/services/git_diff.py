"""Read-only Git diff and revision content adapter for repository governance checks.

All commands executed by this module are strictly read-only (`rev-parse`,
`diff`, `ls-files`, `show`) and never mutate the working tree, index, or refs.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from semapact.exceptions import ValidationError

GitChangeStatus = Literal["A", "M", "D", "T"]
_SUPPORTED_STATUSES: frozenset[str] = frozenset({"A", "M", "D", "T"})


@dataclass(frozen=True, slots=True)
class GitChangedFile:
    """One file changed relative to a Git base reference."""

    path: str
    status: GitChangeStatus


def resolve_git_toplevel(repository_root: str | Path) -> Path:
    """Resolve the canonical top-level directory of a Git repository."""
    root = Path(repository_root).expanduser().resolve()
    if not root.exists():
        raise ValidationError(f"Repository root does not exist: {root}")
    output = _run_git(root, ["rev-parse", "--show-toplevel"])
    toplevel = output.strip()
    if not toplevel:
        raise ValidationError(f"Unable to determine Git repository root for: {root}")
    return Path(toplevel).resolve()


def verify_git_ref(repository_root: str | Path, base_ref: str) -> str:
    """Validate and resolve a Git reference to a commit SHA (fail-closed)."""
    ref = base_ref.strip()
    if not ref:
        raise ValidationError("Git base reference must be a non-empty ref")
    if ref.startswith("-"):
        raise ValidationError(f"Invalid Git base reference: {base_ref!r}")
    toplevel = resolve_git_toplevel(repository_root)
    output = _run_git(toplevel, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"])
    commit_sha = output.strip()
    if not commit_sha:
        raise ValidationError(f"Unable to resolve Git base reference: {base_ref!r}")
    return commit_sha


def list_changed_files_against_ref(
    repository_root: str | Path,
    base_ref: str,
) -> list[GitChangedFile]:
    """List files added, modified, deleted, or untracked relative to `base_ref`.

    Uses `git diff --name-status --no-renames -z <commit>` plus
    `git ls-files --others --exclude-standard -z` so complexity is O(changed files)
    without scanning unchanged tracked files.
    """
    toplevel = resolve_git_toplevel(repository_root)
    commit_sha = verify_git_ref(toplevel, base_ref)

    diff_output = _run_git(
        toplevel,
        ["diff", "--name-status", "--no-renames", "-z", commit_sha],
    )
    by_path: dict[str, GitChangeStatus] = {}
    if diff_output:
        tokens = diff_output.split("\0")
        if tokens and tokens[-1] == "":
            tokens.pop()
        if len(tokens) % 2 != 0:
            raise ValidationError(
                f"Unexpected git diff --name-status -z output for ref {base_ref!r}"
            )
        for index in range(0, len(tokens), 2):
            raw_status = tokens[index]
            raw_path = tokens[index + 1]
            status_code = raw_status[:1]
            if status_code not in _SUPPORTED_STATUSES:
                continue
            normalized_path = _normalize_repo_path(raw_path)
            if normalized_path:
                by_path[normalized_path] = status_code  # type: ignore[assignment]

    untracked_output = _run_git(
        toplevel,
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    if untracked_output:
        for raw_path in untracked_output.split("\0"):
            if not raw_path:
                continue
            normalized_path = _normalize_repo_path(raw_path)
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
    toplevel = resolve_git_toplevel(repository_root)
    commit_sha = verify_git_ref(toplevel, base_ref)
    normalized_path = _normalize_repo_path(relative_path)
    if not normalized_path:
        raise ValidationError("Relative path must be non-empty when reading from Git")
    return _run_git(toplevel, ["show", f"{commit_sha}:{normalized_path}"])


def _normalize_repo_path(path: str) -> str:
    normalized = path.replace("\\", "/").lstrip("/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _run_git(cwd: Path, args: list[str]) -> str:
    git_executable = shutil.which("git")
    if not git_executable:
        raise ValidationError("Git executable not found on PATH")
    proc = subprocess.run(  # noqa: S603
        [git_executable, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValidationError(
            f"Git command failed (`git {' '.join(args)}`): {detail or f'exit code {proc.returncode}'}"
        )
    return proc.stdout
