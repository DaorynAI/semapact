"""Repository-level contract change classification for central contract repositories."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from open_data_contract_standard.model import OpenDataContractStandard
from pydantic import ValidationError as PydanticValidationError

from semapact.application.services.git_diff import (
    list_changed_files_against_ref,
    read_file_at_ref,
    resolve_git_toplevel,
    verify_git_ref,
)
from semapact.exceptions import ValidationError
from semapact.governance import (
    DecisionResult,
    GovernanceDecision,
    evaluate_governance_decision,
)
from semapact.utils.schema_utils import contract_to_model
from semapact.utils.yaml_utils import list_yaml_documents, load_yaml
from semapact.versioning import RequiredBump, suggest_release_version


@dataclass(slots=True)
class RepositoryContractChange:
    """Per-contract change status within a repository comparison."""

    contract_repo_path: str
    status: str
    contract_id: str | None = None
    current_version: str | None = None
    candidate_version: str | None = None
    required_bump: RequiredBump | None = "none"
    suggested_release_version: str | None = None
    reasons: list[str] | None = None
    governance_decision: GovernanceDecision | None = None
    warnings: list[str] | None = None


def matches_path_filters(
    relative_path: str,
    *,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> bool:
    """Return True if `relative_path` satisfies optional include/exclude globs."""
    normalized = _normalize_relative_path(relative_path)
    if include and not any(_compile_glob(pattern).match(normalized) for pattern in include):
        return False
    if exclude and any(_compile_glob(pattern).match(normalized) for pattern in exclude):
        return False
    return True


def classify_contracts_in_repo(
    *,
    base_root: str | Path,
    candidate_root: str | Path,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> list[RepositoryContractChange]:
    """Compare two contract roots using the canonical governance evaluator."""
    base_root_path = Path(base_root).expanduser().resolve()
    candidate_root_path = Path(candidate_root).expanduser().resolve()

    base_index = _relative_contract_index(base_root_path)
    candidate_index = _relative_contract_index(candidate_root_path)

    results: list[RepositoryContractChange] = []
    for relative_path in sorted(set(base_index) | set(candidate_index)):
        if not matches_path_filters(relative_path, include=include, exclude=exclude):
            continue

        base_path = base_index.get(relative_path)
        candidate_path = candidate_index.get(relative_path)

        if base_path is None:
            if candidate_path is None:
                raise RuntimeError(f"Missing candidate contract path for {relative_path}")
            candidate = contract_to_model(load_yaml(candidate_path))
            results.append(
                RepositoryContractChange(
                    contract_repo_path=relative_path,
                    status="added",
                    contract_id=str(candidate.id or ""),
                    candidate_version=str(candidate.version or ""),
                    required_bump=None,
                    reasons=["New governed contract"],
                )
            )
            continue

        if candidate_path is None:
            base = contract_to_model(load_yaml(base_path))
            results.append(
                RepositoryContractChange(
                    contract_repo_path=relative_path,
                    status="removed",
                    contract_id=str(base.id or ""),
                    current_version=str(base.version or ""),
                    required_bump=None,
                    reasons=["Governed contract missing from candidate root"],
                )
            )
            continue

        base = contract_to_model(load_yaml(base_path))
        candidate = contract_to_model(load_yaml(candidate_path))
        results.append(_evaluate_contract_pair(relative_path, base, candidate))
    return results


def classify_contracts_against_git_ref(
    *,
    base_ref: str,
    repository_root: str | Path = ".",
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> list[RepositoryContractChange]:
    """Classify only YAML contracts changed relative to `base_ref` in O(changes).

    Uses strictly read-only Git commands (`git diff --name-status --no-renames`
    and `git show <ref>:<path>`). If a base contract at `base_ref` cannot be
    parsed as valid ODCS but the candidate contract is valid ODCS, records a
    `repaired` entry with an explicit warning and skips breaking diff instead
    of blocking the repair PR. Invalid candidates always fail closed.
    """
    toplevel = resolve_git_toplevel(repository_root)
    commit_sha = verify_git_ref(toplevel, base_ref)
    changed_files = list_changed_files_against_ref(toplevel, commit_sha)

    results: list[RepositoryContractChange] = []
    for entry in changed_files:
        relative_path = entry.path
        if not _is_yaml_path(relative_path):
            continue
        if not matches_path_filters(relative_path, include=include, exclude=exclude):
            continue

        if entry.status == "A":
            candidate = _load_candidate_odcs_file(toplevel / relative_path, relative_path)
            results.append(
                RepositoryContractChange(
                    contract_repo_path=relative_path,
                    status="added",
                    contract_id=str(candidate.id or ""),
                    candidate_version=str(candidate.version or ""),
                    required_bump=None,
                    reasons=["New governed contract"],
                )
            )
            continue

        if entry.status == "D":
            base_text = read_file_at_ref(toplevel, commit_sha, relative_path)
            try:
                base = _parse_odcs_yaml_text(base_text, label=f"{base_ref}:{relative_path}")
            except ValidationError as exc:
                results.append(
                    RepositoryContractChange(
                        contract_repo_path=relative_path,
                        status="removed",
                        contract_id=None,
                        current_version=None,
                        required_bump=None,
                        reasons=["Removed file could not be parsed as valid ODCS at base ref"],
                        warnings=[
                            f"Base contract at '{base_ref}:{relative_path}' could not be parsed as valid ODCS: {exc}"
                        ],
                    )
                )
                continue
            results.append(
                RepositoryContractChange(
                    contract_repo_path=relative_path,
                    status="removed",
                    contract_id=str(base.id or ""),
                    current_version=str(base.version or ""),
                    required_bump=None,
                    reasons=["Governed contract missing from candidate root"],
                )
            )
            continue

        # Modified ("M") or type-changed ("T"): validate candidate first (fail-closed)
        candidate = _load_candidate_odcs_file(toplevel / relative_path, relative_path)
        base_text = read_file_at_ref(toplevel, commit_sha, relative_path)
        try:
            base = _parse_odcs_yaml_text(base_text, label=f"{base_ref}:{relative_path}")
        except ValidationError as exc:
            results.append(
                RepositoryContractChange(
                    contract_repo_path=relative_path,
                    status="repaired",
                    contract_id=str(candidate.id or ""),
                    current_version=None,
                    candidate_version=str(candidate.version or ""),
                    required_bump=None,
                    suggested_release_version=None,
                    reasons=[
                        "Candidate contract is valid ODCS and repairs an unparseable base contract; breaking diff skipped"
                    ],
                    governance_decision=None,
                    warnings=[
                        f"Base contract at '{base_ref}:{relative_path}' could not be parsed as valid ODCS; skipped breaking-change diff: {exc}"
                    ],
                )
            )
            continue

        results.append(_evaluate_contract_pair(relative_path, base, candidate))

    return results


def repository_change_to_dict(change: RepositoryContractChange) -> dict[str, Any]:
    """Serialize repository classification for CLI and CI matrix consumers."""
    decision = (
        change.governance_decision.model_dump(mode="json")
        if change.governance_decision is not None
        else None
    )
    warnings = list(change.warnings) if change.warnings else []
    return {
        "contract_repo_path": change.contract_repo_path,
        "contractRepoPath": change.contract_repo_path,
        "artifact_key": _artifact_key(change.contract_repo_path),
        "artifactKey": _artifact_key(change.contract_repo_path),
        "status": change.status,
        "contract_id": change.contract_id,
        "contractId": change.contract_id,
        "current_version": change.current_version,
        "currentVersion": change.current_version,
        "candidate_version": change.candidate_version,
        "candidateVersion": change.candidate_version,
        "required_bump": change.required_bump,
        "requiredBump": change.required_bump,
        "suggested_release_version": change.suggested_release_version,
        "suggestedReleaseVersion": change.suggested_release_version,
        "reasons": change.reasons,
        "warnings": warnings,
        "governance_decision": decision,
        "governanceDecision": decision,
    }


def _evaluate_contract_pair(
    relative_path: str,
    base: OpenDataContractStandard,
    candidate: OpenDataContractStandard,
) -> RepositoryContractChange:
    decision = evaluate_governance_decision(base, candidate)
    status = (
        "blocked"
        if decision.decision is DecisionResult.BLOCK
        else ("changed" if decision.evidence.has_changes else "unchanged")
    )
    required_bump = decision.required_version_bump
    return RepositoryContractChange(
        contract_repo_path=relative_path,
        status=status,
        contract_id=str(base.id or ""),
        current_version=str(base.version or ""),
        candidate_version=str(candidate.version or ""),
        required_bump=required_bump,
        suggested_release_version=(
            suggest_release_version(str(base.version or ""), required_bump)
            if required_bump != "none"
            else None
        ),
        reasons=[reason.message for reason in decision.reasons]
        or ["No contract changes detected"],
        governance_decision=decision,
    )


def _load_candidate_odcs_file(path: Path, relative_path: str) -> OpenDataContractStandard:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(
            f"Unable to read candidate contract '{relative_path}': {exc}"
        ) from exc
    return _parse_odcs_yaml_text(text, label=relative_path)


def _parse_odcs_yaml_text(source_yaml: str, *, label: str) -> OpenDataContractStandard:
    try:
        payload = yaml.safe_load(source_yaml)
    except yaml.YAMLError as exc:
        raise ValidationError(f"Invalid YAML in contract '{label}': {exc}") from exc

    if not isinstance(payload, dict):
        raise ValidationError(
            f"Contract '{label}' YAML must deserialize into a mapping object"
        )

    spec_version = payload.get("dataContractSpecification") or payload.get("apiVersion", "")
    if not (str(spec_version).startswith("3.") or str(spec_version).startswith("v3.")):
        raise ValidationError(
            f"Contract '{label}' requires ODCS version 3.x, found: {spec_version!r}"
        )

    try:
        return OpenDataContractStandard.model_validate(payload)
    except PydanticValidationError as exc:
        raise ValidationError(
            f"ODCS contract validation failed for '{label}': {exc}"
        ) from exc


def _relative_contract_index(root: Path) -> dict[str, Path]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path
        for path in (Path(item) for item in list_yaml_documents(root))
    }


def _artifact_key(contract_repo_path: str) -> str:
    """Return a collision-resistant filesystem/artifact key for one repo-relative path."""
    return hashlib.sha256(contract_repo_path.encode("utf-8")).hexdigest()


def _is_yaml_path(path: str) -> bool:
    lowered = path.lower()
    return lowered.endswith(".yaml") or lowered.endswith(".yml")


def _normalize_relative_path(path: str) -> str:
    normalized = path.replace("\\", "/").lstrip("/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


@lru_cache(maxsize=256)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob pattern with `**`, `*`, `?`, and `[...]` into a regex."""
    normalized = _normalize_relative_path(pattern)
    parts: list[str] = ["\\A"]
    index = 0
    length = len(normalized)
    while index < length:
        if normalized[index : index + 4] == "/**/":
            parts.append("(?:/|/.+/)")
            index += 4
        elif index == 0 and normalized[index : index + 3] == "**/":
            parts.append("(?:.+/)?")
            index += 3
        elif normalized[index : index + 3] == "/**" and index + 3 == length:
            parts.append("/.*")
            index += 3
        elif normalized[index : index + 2] == "**":
            parts.append(".*")
            index += 2
        elif normalized[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif normalized[index] == "?":
            parts.append("[^/]")
            index += 1
        elif normalized[index] == "[":
            end = index + 1
            if end < length and normalized[end] in ("!", "^"):
                end += 1
            if end < length and normalized[end] == "]":
                end += 1
            while end < length and normalized[end] != "]":
                end += 1
            if end >= length:
                parts.append(re.escape("["))
                index += 1
            else:
                content = normalized[index + 1 : end]
                if content.startswith("!"):
                    content = "^" + content[1:]
                parts.append(f"[{content}]")
                index = end + 1
        else:
            parts.append(re.escape(normalized[index]))
            index += 1
    parts.append("\\Z")
    return re.compile("".join(parts))
