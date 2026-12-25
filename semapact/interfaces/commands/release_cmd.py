from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from semapact.application.services.governance import GovernanceService
from semapact.application.services.release_planning import ReleasePlanningService

if TYPE_CHECKING:
    from semapact.application.services.repository_classification import (
        RepositoryContractChange,
    )
    from semapact.interfaces.outcomes import ProcessOutcome


def run_release_assess(args: argparse.Namespace) -> dict[str, Any]:
    """Build one immutable target-neutral ReleaseBundle."""
    from semapact.application.services.release_workflow import ReleaseWorkflowService
    from semapact.core.loader import ContractLoader

    loader = ContractLoader(runtime_context=args.runtime_context)
    base_contract = loader.load(args.base)
    candidate_contract = loader.load(args.candidate)
    bundle = ReleaseWorkflowService().assess(
        base_contract,
        candidate_contract,
        base_revision_ref=args.base_revision_ref,
        candidate_revision_ref=args.candidate_revision_ref,
        authority_reference=args.authority_reference,
        activate_for_initial_release=bool(
            getattr(args, "activate_for_initial_release", False)
        ),
    )
    if args.bundle_out:
        _write_model_artifact(args.bundle_out, bundle)
    return bundle.model_dump(mode="json")


def run_release_approve(args: argparse.Namespace) -> dict[str, Any]:
    """Record explicit REVIEW approval for one exact ReleaseBundle."""
    from semapact.application.models.release import ReleaseBundle
    from semapact.application.services.release_workflow import ReleaseWorkflowService
    from semapact.interfaces.parsing import parse_iso_timestamp
    from semapact.platforms.git import GitWorkingTreeHistoryRepository

    bundle = _load_model(args.bundle, ReleaseBundle)
    approval = ReleaseWorkflowService().approve(
        bundle,
        actor_reference=args.actor_reference,
        recorded_at=parse_iso_timestamp(args.recorded_at),
        comment=args.comment,
    )
    GitWorkingTreeHistoryRepository(args.repository_root).put_approval_record(approval)
    if args.approval_out:
        _write_model_artifact(args.approval_out, approval)
    return approval.model_dump(mode="json")


def run_release_finalize(args: argparse.Namespace) -> dict[str, Any]:
    """Finalize one exact release, persist ledger fact, and materialize versioned ODCS."""
    from semapact.application.models.release import ReleaseBundle
    from semapact.application.services.release_approval import ReleaseApprovalResolver
    from semapact.application.services.release_workflow import ReleaseFinalizer
    from semapact.approval import ApprovalRecord
    from semapact.governance import DecisionResult
    from semapact.platforms.git import GitWorkingTreeHistoryRepository
    from semapact.utils.yaml_utils import dump_yaml

    bundle = _load_model(args.bundle, ReleaseBundle)
    repository = GitWorkingTreeHistoryRepository(args.repository_root)
    approval = None
    resolver = ReleaseApprovalResolver(repository)
    approval_path = getattr(args, "approval", None)
    if approval_path:
        approval = _load_model(approval_path, ApprovalRecord)
        if resolver.has_conflict(bundle):
            from semapact.exceptions import ValidationError

            raise ValidationError(
                "Persisted release approval history contains conflicting exact review evidence"
            )
    elif bundle.decision.decision is DecisionResult.REVIEW:
        approval = resolver.resolve(bundle)

    record = ReleaseFinalizer().finalize(
        bundle,
        approval=approval,
    )
    repository.put_contract_release(record)
    output_path = dump_yaml(bundle.release_snapshot.to_contract(), args.output_contract)
    release_out = getattr(args, "release_out", None)
    if release_out:
        _write_model_artifact(release_out, record)
    return {
        "contractReleaseId": record.contract_release_id,
        "contractId": record.contract_id,
        "contractVersion": record.contract_version,
        "sourceRevisionRef": record.source_revision_ref,
        "releaseBundleDigest": bundle.bundle_digest,
        "outputContract": str(output_path),
        "releaseArtifact": release_out,
    }


def _load_model(path: str, model_type):
    from pydantic import ValidationError as PydanticValidationError

    from semapact.exceptions import ValidationError

    try:
        return model_type.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, PydanticValidationError) as exc:
        raise ValidationError(
            f"Invalid {model_type.__name__} artifact '{path}': {exc}"
        ) from exc


def _write_model_artifact(path: str, model) -> None:
    artifact_path = Path(path)
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_text(
        json.dumps(
            model.model_dump(mode="json"),
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

def run_release_classify(args: argparse.Namespace) -> dict[str, Any]:
    """Analyze one change without creating canonical release artifacts."""
    from dataclasses import asdict

    from semapact.core.loader import ContractLoader
    from semapact.governance import GovernanceOperation, evaluate_governance_gate
    from semapact.versioning import increment_version

    loader = ContractLoader(runtime_context=args.runtime_context)
    base_contract = loader.load(args.base)
    candidate_contract = loader.load(args.candidate)

    decision = GovernanceService().evaluate(
        base_contract,
        candidate_contract,
    )
    evaluate_governance_gate(decision, GovernanceOperation.ANALYZE)

    current_version = str(base_contract.version or "")
    required_bump = decision.required_version_bump
    breaking_list = [asdict(bc) for bc in decision.policy.breaking_changes]
    reasons_list = [r.message for r in decision.reasons] or ["No contract changes detected"]

    if decision.evidence.has_changes and required_bump in {"minor", "major"}:
        suggested_next_version = increment_version(current_version, required_bump)
    else:
        suggested_next_version = current_version

    return {
        "contractId": str(base_contract.id or ""),
        "currentVersion": current_version,
        "candidateVersion": str(candidate_contract.version or ""),
        "hasChanges": decision.evidence.has_changes,
        "requiredBump": required_bump,
        "suggestedNextVersion": suggested_next_version,
        "reasons": reasons_list,
        "breakingChanges": breaking_list,
        "governanceDecision": decision.model_dump(mode="json"),
    }


def run_release_plan(args: argparse.Namespace) -> dict[str, Any]:
    """Produce exact canonical M2 planning artifacts from one governance pass."""
    from semapact.core.loader import ContractLoader

    loader = ContractLoader(runtime_context=args.runtime_context)
    base_contract = loader.load(args.base)
    candidate_contract = loader.load(args.candidate)

    result = ReleasePlanningService().plan(
        base_contract,
        candidate_contract,
        base_revision_ref=args.base_revision_ref,
        candidate_revision_ref=args.candidate_revision_ref,
        authority_reference=args.authority_reference,
    )
    return {
        "governanceDecision": result.decision.model_dump(mode="json"),
        "changeSet": result.change_set.model_dump(mode="json"),
        "releasePlan": result.release_plan.model_dump(mode="json"),
        "versionResolution": result.version_resolution.model_dump(mode="json"),
    }



def run_release_classify_repo(args: argparse.Namespace) -> dict[str, Any]:
    payload, _ = run_release_classify_repo_command(args)
    return payload


def run_release_classify_repo_command(
    args: argparse.Namespace,
) -> tuple[dict[str, Any], ProcessOutcome]:
    from semapact.application.services.repository_classification import (
        classify_contracts_against_git_ref,
        classify_contracts_in_repo,
        repository_change_to_dict,
    )
    from semapact.exceptions import ValidationError

    base_ref = getattr(args, "base_ref", None)
    base_root = getattr(args, "base_root", None)
    candidate_root = getattr(args, "candidate_root", None)
    repository_root = getattr(args, "repository_root", ".")
    include = tuple(getattr(args, "include", None) or ())
    exclude = tuple(getattr(args, "exclude", None) or ())
    fail_on = str(getattr(args, "fail_on", "none") or "none")

    if base_ref and (base_root or candidate_root):
        raise ValidationError(
            "--base-ref is mutually exclusive with --base-root and --candidate-root"
        )

    if base_ref:
        results = classify_contracts_against_git_ref(
            base_ref=base_ref,
            repository_root=repository_root,
            include=include,
            exclude=exclude,
        )
    elif base_root and candidate_root:
        results = classify_contracts_in_repo(
            base_root=base_root,
            candidate_root=candidate_root,
            include=include,
            exclude=exclude,
        )
    else:
        raise ValidationError(
            "Specify either --base-ref or both --base-root and --candidate-root"
        )

    outcome = resolve_classify_repo_outcome(results, fail_on=fail_on)
    payload = {"contracts": [repository_change_to_dict(item) for item in results]}
    return payload, outcome


def resolve_classify_repo_outcome(
    results: Sequence[RepositoryContractChange],
    *,
    fail_on: str,
) -> ProcessOutcome:
    """Resolve standardized ProcessOutcome for `release classify-repo --fail-on`."""
    from semapact.governance import DecisionResult
    from semapact.interfaces.outcomes import ProcessOutcome

    if fail_on == "none":
        return ProcessOutcome.SUCCESS

    has_block = any(
        item.status == "blocked"
        or (
            item.governance_decision is not None
            and item.governance_decision.decision is DecisionResult.BLOCK
        )
        for item in results
    )
    if has_block:
        return ProcessOutcome.GOVERNANCE_BLOCKED

    if fail_on == "block":
        return ProcessOutcome.SUCCESS

    has_removed_governed = any(
        item.status == "removed" and bool(item.contract_id)
        for item in results
    )

    if fail_on == "breaking":
        has_breaking = has_removed_governed or any(
            item.governance_decision is not None and item.governance_decision.breaking
            for item in results
        )
        return ProcessOutcome.REVIEW_REQUIRED if has_breaking else ProcessOutcome.SUCCESS

    if fail_on == "review":
        has_review = has_removed_governed or any(
            item.governance_decision is not None
            and item.governance_decision.decision is DecisionResult.REVIEW
            for item in results
        )
        return ProcessOutcome.REVIEW_REQUIRED if has_review else ProcessOutcome.SUCCESS

    from semapact.exceptions import ValidationError

    raise ValidationError(f"Unsupported --fail-on policy: {fail_on!r}")


