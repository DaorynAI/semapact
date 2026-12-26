"""Unit & integration tests for trusted workflow definitions, linter, loader, and renderer (#132)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError as PydanticValidationError

from semapact.application.services.builtin_checks import BUILTIN_CHECK_IDS
from semapact.application.services.workflow import WorkflowService
from semapact.exceptions import ValidationError
from semapact.workflow import (
    GateStep,
    PinnedWorkflow,
    TaskStep,
    TerminalState,
    TrustedWorkflowLoader,
    WaitStep,
    WorkflowBudgets,
    WorkflowDefinition,
    lint_workflow,
    lint_workflow_file,
    list_installed_profiles,
    render_workflow,
)


def _valid_workflow_dict() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": "sample-delivery-v1",
        "version": "1.0.0",
        "description": "Sample trusted delivery workflow",
        "entry_step": "implement",
        "budgets": {
            "max_total_attempts": 5,
            "max_back_edges": 2,
            "max_wall_time_seconds": 1800,
            "max_token_budget": 100000,
            "max_cloud_compute_seconds": 300,
        },
        "steps": [
            {
                "step_id": "implement",
                "kind": "task",
                "description": "Implement contract change",
                "allowed_actions": ["edit_contract", "edit_sql"],
                "exit_checks": ["odcs.lint", "governance.policy"],
                "max_attempts": 3,
                "on_pass": "verify_gate",
                "on_fail": "implement",
                "on_block": "BLOCKED",
            },
            {
                "step_id": "verify_gate",
                "kind": "gate",
                "description": "Run independent checks",
                "checks": ["odcs.lint", "source.recon"],
                "required_operation": "PROPOSE",
                "on_pass": "await_review",
                "on_fail": "implement",
                "on_block": "BLOCKED",
            },
            {
                "step_id": "await_review",
                "kind": "wait",
                "description": "Wait for human or CI event",
                "expected_event_types": ["ci.completed", "review.approved"],
                "timeout_seconds": 900,
                "preserve_attempt_budget": True,
                "on_event": "COMPLETED",
                "on_timeout": "BLOCKED",
                "on_cancel": "ABORTED",
            },
        ],
    }


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo_with_workflow(tmp_path: Path, rel_path: str = "workflows/delivery.yaml") -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Engineer")
    _git(repo, "config", "user.email", "test@example.com")

    wf_file = repo / rel_path
    wf_file.parent.mkdir(parents=True, exist_ok=True)
    wf_file.write_text(yaml.safe_dump(_valid_workflow_dict(), sort_keys=False), encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", "Add trusted workflow")
    main_sha = _git(repo, "rev-parse", "refs/heads/main")
    # Also create a bare origin remote so origin/main tests work cleanly
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    return repo, main_sha


# ---------------------------------------------------------------------------
# 1. Schema Validation Tests
# ---------------------------------------------------------------------------


def test_valid_workflow_schema_parses_all_step_kinds_and_is_immutable() -> None:
    wf = WorkflowDefinition.model_validate(_valid_workflow_dict())
    assert wf.schema_version == "1.0"
    assert wf.workflow_id == "sample-delivery-v1"
    assert wf.version == "1.0.0"
    assert isinstance(wf.budgets, WorkflowBudgets)
    assert isinstance(wf.steps[0], TaskStep)
    assert isinstance(wf.steps[1], GateStep)
    assert isinstance(wf.steps[2], WaitStep)
    assert wf.canonical_digest().startswith("sha256:")
    assert len(wf.canonical_digest()) == 71

    with pytest.raises(PydanticValidationError):
        wf.workflow_id = "mutated"  # type: ignore[misc]


def test_extra_fields_and_invalid_schema_version_are_rejected() -> None:
    bad_extra = _valid_workflow_dict()
    bad_extra["unexpected_field"] = True
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(bad_extra)

    bad_ver = _valid_workflow_dict()
    bad_ver["schema_version"] = "2.0"
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(bad_ver)

    bad_slug = _valid_workflow_dict()
    bad_slug["workflow_id"] = "../Evil Workflow"
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(bad_slug)

    bad_semver = _valid_workflow_dict()
    bad_semver["version"] = "not-a-semver"
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(bad_semver)


def test_step_invariants_reject_empty_checks_duplicate_actions_and_wait_budget_false() -> None:
    # Missing exit_checks on task
    d = _valid_workflow_dict()
    d["steps"][0]["exit_checks"] = []
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(d)

    # Empty checks on gate
    d = _valid_workflow_dict()
    d["steps"][1]["checks"] = []
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(d)

    # WaitStep preserve_attempt_budget=False must be rejected
    d = _valid_workflow_dict()
    d["steps"][2]["preserve_attempt_budget"] = False
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(d)

    # Duplicate allowed_actions rejected
    d = _valid_workflow_dict()
    d["steps"][0]["allowed_actions"] = ["edit_contract", "edit_contract"]
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(d)

    # Empty event type / duplicate event type rejected
    d = _valid_workflow_dict()
    d["steps"][2]["expected_event_types"] = ["ci.completed", "ci.completed"]
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(d)

    # Duplicate step_id rejected
    d = _valid_workflow_dict()
    d["steps"][1]["step_id"] = "implement"
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(d)

    # Step colliding with terminal state rejected
    d = _valid_workflow_dict()
    d["steps"][0]["step_id"] = TerminalState.COMPLETED.value
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(d)


# ---------------------------------------------------------------------------
# 2. Structural Linter Tests
# ---------------------------------------------------------------------------


def test_linter_passes_valid_workflow_and_rejects_unknown_check_ids() -> None:
    wf = WorkflowDefinition.model_validate(_valid_workflow_dict())
    report = lint_workflow(wf, allowed_check_ids=frozenset(BUILTIN_CHECK_IDS))
    assert report.valid is True
    assert report.issues == ()

    bad = _valid_workflow_dict()
    bad["steps"][1]["checks"] = ["odcs.lint", "totally.fake.check"]
    wf_bad = WorkflowDefinition.model_validate(bad)
    bad_report = lint_workflow(wf_bad, allowed_check_ids=frozenset(BUILTIN_CHECK_IDS))
    assert bad_report.valid is False
    assert any(i.code == "UNKNOWN_CHECK_ID" and "totally.fake.check" in i.message for i in bad_report.issues)


def test_linter_catches_missing_entry_unknown_routes_unreachable_and_no_completed_path() -> None:
    # Missing entry_step
    d = _valid_workflow_dict()
    d["entry_step"] = "nonexistent"
    rep = lint_workflow(WorkflowDefinition.model_validate(d))
    assert not rep.valid
    assert any(i.code == "ENTRY_STEP_MISSING" for i in rep.issues)

    # Unknown route target
    d = _valid_workflow_dict()
    d["steps"][0]["on_pass"] = "ghost_step"
    rep = lint_workflow(WorkflowDefinition.model_validate(d))
    assert not rep.valid
    assert any(i.code == "UNKNOWN_ROUTE_TARGET" for i in rep.issues)

    # Unreachable orphan step
    d = _valid_workflow_dict()
    d["steps"].append(
        {
            "step_id": "orphan_gate",
            "kind": "gate",
            "description": "Never reachable",
            "checks": ["odcs.lint"],
            "on_pass": "COMPLETED",
            "on_fail": "BLOCKED",
        }
    )
    rep = lint_workflow(WorkflowDefinition.model_validate(d))
    assert not rep.valid
    assert any(i.code == "UNREACHABLE_STEP" and "orphan_gate" in i.path for i in rep.issues)

    # No path to COMPLETED
    d = _valid_workflow_dict()
    d["steps"][2]["on_event"] = "BLOCKED"
    rep = lint_workflow(WorkflowDefinition.model_validate(d))
    assert not rep.valid
    assert any(i.code == "NO_PATH_TO_COMPLETED" for i in rep.issues)


def test_linter_rejects_unbounded_zero_back_edge_gate_and_wait_cycles() -> None:
    # Pure gate -> gate cycle with max_back_edges == 0 must fail closed
    d = _valid_workflow_dict()
    d["budgets"]["max_back_edges"] = 0
    d["steps"] = [
        {
            "step_id": "gate_a",
            "kind": "gate",
            "description": "Gate A",
            "checks": ["odcs.lint"],
            "on_pass": "COMPLETED",
            "on_fail": "gate_b",
            "on_block": "BLOCKED",
        },
        {
            "step_id": "gate_b",
            "kind": "gate",
            "description": "Gate B",
            "checks": ["governance.policy"],
            "on_pass": "gate_a",
            "on_fail": "BLOCKED",
            "on_block": "BLOCKED",
        },
    ]
    d["entry_step"] = "gate_a"
    rep = lint_workflow(WorkflowDefinition.model_validate(d))
    assert not rep.valid
    assert any(i.code == "UNBOUNDED_CYCLE" for i in rep.issues)

    # Same cycle becomes bounded when max_back_edges > 0
    d["budgets"]["max_back_edges"] = 1
    rep_bounded = lint_workflow(WorkflowDefinition.model_validate(d))
    assert rep_bounded.valid is True

    # Self-looping wait step with max_back_edges == 0 fails closed
    d_wait = _valid_workflow_dict()
    d_wait["budgets"]["max_back_edges"] = 0
    d_wait["steps"][2]["on_timeout"] = "await_review"
    rep_wait = lint_workflow(WorkflowDefinition.model_validate(d_wait))
    assert not rep_wait.valid
    assert any(i.code == "UNBOUNDED_CYCLE" for i in rep_wait.issues)


# ---------------------------------------------------------------------------
# 3. Bundled Profile & Renderer Tests
# ---------------------------------------------------------------------------


def test_bundled_contract_delivery_v1_profile_lints_clean_and_renders_all_formats() -> None:
    profiles = list_installed_profiles()
    assert "contract-delivery-v1" in profiles

    service = WorkflowService()
    pinned = service.load_profile("contract-delivery-v1")
    assert isinstance(pinned, PinnedWorkflow)
    assert pinned.source_kind == "installed_profile"
    assert pinned.source_ref.startswith("profile:contract-delivery-v1@")
    assert pinned.resolved_commit_sha is None
    assert pinned.content_sha256.startswith("sha256:")
    assert pinned.canonical_digest == pinned.definition.canonical_digest()

    lint_outcome = service.lint_profile("contract-delivery-v1")
    assert lint_outcome.report.valid is True

    text_out = render_workflow(pinned, output_format="text")
    assert "contract-delivery-v1" in text_out
    assert "implement_change" in text_out
    assert "COMPLETED" in text_out

    json_out = render_workflow(pinned, output_format="json")
    parsed = json.loads(json_out)
    assert parsed["workflow"]["workflow_id"] == "contract-delivery-v1"
    assert parsed["pinned"]["source_kind"] == "installed_profile"
    assert parsed["canonical_digest"] == pinned.canonical_digest

    mermaid_out = render_workflow(pinned, output_format="mermaid")
    assert mermaid_out.startswith("flowchart TD")
    assert '["' in mermaid_out
    assert "<" not in mermaid_out and ">" not in mermaid_out.replace("-->", "").replace("|", "")
    # Determinism check
    assert render_workflow(pinned, output_format="mermaid") == mermaid_out


def test_installed_profile_loader_rejects_traversal_and_unknown_profiles() -> None:
    loader = TrustedWorkflowLoader()
    for bad_name in ("", "../secret", "a/b", "a\\b", "nonexistent-profile"):
        with pytest.raises(ValidationError):
            loader.load_installed_profile(bad_name)


# ---------------------------------------------------------------------------
# 4. Anti-Tampering Protected Git Revision Loader Tests
# ---------------------------------------------------------------------------


def test_protected_git_loader_pins_exact_commit_and_ignores_worktree_tampering(tmp_path: Path) -> None:
    repo, main_sha = _init_git_repo_with_workflow(tmp_path)
    loader = TrustedWorkflowLoader(allowed_check_ids=frozenset(BUILTIN_CHECK_IDS))

    pinned_main = loader.load_from_protected_git_ref(repo, "refs/heads/main", "workflows/delivery.yaml")
    pinned_origin = loader.load_from_protected_git_ref(repo, "origin/main", "workflows/delivery.yaml")
    pinned_sha = loader.load_from_protected_git_ref(repo, main_sha, "workflows/delivery.yaml")

    assert pinned_main.source_kind == "protected_git_ref"
    assert pinned_main.resolved_commit_sha == main_sha
    assert pinned_main.source_ref == f"git:{main_sha}:workflows/delivery.yaml"
    assert pinned_origin.content_sha256 == pinned_main.content_sha256
    assert pinned_sha.canonical_digest == pinned_main.canonical_digest

    # 1. Poison the workflow file in the agent's working tree (strip checks / add forbidden action)
    wf_file = repo / "workflows/delivery.yaml"
    poisoned = _valid_workflow_dict()
    poisoned["steps"][0]["allowed_actions"] = ["drop_prod_database"]
    poisoned["steps"][1]["checks"] = ["odcs.lint"]
    wf_file.write_text(yaml.safe_dump(poisoned, sort_keys=False), encoding="utf-8")

    pinned_after_poison = loader.load_from_protected_git_ref(repo, "origin/main", "workflows/delivery.yaml")
    assert pinned_after_poison.content_sha256 == pinned_main.content_sha256
    assert pinned_after_poison.canonical_digest == pinned_main.canonical_digest
    assert pinned_after_poison.definition == pinned_main.definition

    # 2. Commit poisoned workflow onto an unmerged feature branch
    _git(repo, "checkout", "-b", "agent/tamper-branch")
    _git(repo, "add", "workflows/delivery.yaml")
    _git(repo, "commit", "-m", "Agent tries to weaken workflow")
    tamper_sha = _git(repo, "rev-parse", "HEAD")

    # Protected ref STILL yields untouched main workflow
    pinned_from_branch_checkout = loader.load_from_protected_git_ref(repo, "origin/main", "workflows/delivery.yaml")
    assert pinned_from_branch_checkout.content_sha256 == pinned_main.content_sha256

    # Unprotected branch name, HEAD, and unmerged commit SHA MUST all fail closed!
    for untrusted_ref in ("HEAD", "agent/tamper-branch", "refs/heads/agent/tamper-branch", tamper_sha):
        with pytest.raises(ValidationError):
            loader.load_from_protected_git_ref(repo, untrusted_ref, "workflows/delivery.yaml")

    # 3. Delete the workflow file completely in the working tree
    wf_file.unlink()
    pinned_after_delete = loader.load_from_protected_git_ref(repo, "refs/heads/main", "workflows/delivery.yaml")
    assert pinned_after_delete.content_sha256 == pinned_main.content_sha256


def test_protected_git_loader_rejects_traversal_and_raw_file_paths(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_workflow(tmp_path)
    loader = TrustedWorkflowLoader()

    assert not hasattr(loader, "load_from_file")
    for bad_path in (
        "",
        "/etc/passwd",
        "../outside.yaml",
        "workflows/../delivery.yaml",
        "workflows\\delivery.yaml",
        "workflows/delivery.txt",
        "-evil.yaml",
    ):
        with pytest.raises(ValidationError):
            loader.load_from_protected_git_ref(repo, "refs/heads/main", bad_path)

    for bad_ref in ("", "--all", "main..HEAD", "origin/main~1", "main:workflows/delivery.yaml"):
        with pytest.raises(ValidationError):
            loader.load_from_protected_git_ref(repo, bad_ref, "workflows/delivery.yaml")


def test_offline_lint_workflow_file_handles_non_utf8_and_malformed_yaml(tmp_path: Path) -> None:
    bad_utf8 = tmp_path / "binary.yaml"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x01")
    defn, rep = lint_workflow_file(bad_utf8)
    assert defn is None
    assert rep.valid is False
    assert any(i.code == "WORKFLOW_DECODE_ERROR" for i in rep.issues)

    bad_yaml = tmp_path / "broken.yaml"
    bad_yaml.write_text("schema_version: [unclosed", encoding="utf-8")
    defn2, rep2 = lint_workflow_file(bad_yaml)
    assert defn2 is None
    assert rep2.valid is False
    assert any(i.code == "WORKFLOW_YAML_ERROR" for i in rep2.issues)


def test_task_bounded_cycle_allowed_when_max_back_edges_is_zero() -> None:
    d = _valid_workflow_dict()
    d["budgets"]["max_back_edges"] = 0
    # implement (task) -> verify_gate (gate) -> implement (task) is bounded by task.max_attempts
    rep = lint_workflow(
        WorkflowDefinition.model_validate(d),
        allowed_check_ids=frozenset(BUILTIN_CHECK_IDS),
    )
    assert rep.valid is True
    assert rep.issues == ()


def test_pinned_workflow_provenance_invariants_and_renderer_errors() -> None:
    wf = WorkflowDefinition.model_validate(_valid_workflow_dict())
    valid_digest = wf.canonical_digest()
    fake_content = "sha256:" + ("a" * 64)

    # protected_git_ref without commit SHA must fail
    with pytest.raises(PydanticValidationError):
        PinnedWorkflow(
            definition=wf,
            source_kind="protected_git_ref",
            source_ref="git:abc:workflows/delivery.yaml",
            resolved_commit_sha=None,
            content_sha256=fake_content,
            canonical_digest=valid_digest,
        )

    # installed_profile with commit SHA must fail
    with pytest.raises(PydanticValidationError):
        PinnedWorkflow(
            definition=wf,
            source_kind="installed_profile",
            source_ref="profile:sample@1.0.0",
            resolved_commit_sha="b" * 40,
            content_sha256=fake_content,
            canonical_digest=valid_digest,
        )

    # mismatched canonical_digest must fail
    with pytest.raises(PydanticValidationError):
        PinnedWorkflow(
            definition=wf,
            source_kind="installed_profile",
            source_ref="profile:sample@1.0.0",
            resolved_commit_sha=None,
            content_sha256=fake_content,
            canonical_digest="sha256:" + ("0" * 64),
        )

    # Unsupported render format fails closed
    with pytest.raises(ValueError, match="Unsupported workflow render format"):
        render_workflow(wf, output_format="xml")  # type: ignore[arg-type]


def test_protected_git_commit_with_invalid_workflow_fails_closed(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_workflow(tmp_path)
    bad = _valid_workflow_dict()
    bad["steps"][0]["exit_checks"] = ["unknown.check"]
    (repo / "workflows/bad.yaml").write_text(yaml.safe_dump(bad, sort_keys=False), encoding="utf-8")
    _git(repo, "add", "workflows/bad.yaml")
    _git(repo, "commit", "-m", "Add invalid workflow on main")

    loader = TrustedWorkflowLoader(allowed_check_ids=frozenset(BUILTIN_CHECK_IDS))
    with pytest.raises(ValidationError, match="UNKNOWN_CHECK_ID"):
        loader.load_from_protected_git_ref(repo, "refs/heads/main", "workflows/bad.yaml")

    pinned, defn, report, source_ref = loader.lint_protected_git_ref(
        repo, "refs/heads/main", "workflows/bad.yaml"
    )
    assert pinned is None
    assert defn is not None
    assert report.valid is False
    assert source_ref.startswith("git:")
    assert any(i.code == "UNKNOWN_CHECK_ID" for i in report.issues)


# ---------------------------------------------------------------------------
# 5. Review Hardening Regression Tests (Must-Fix #1–#3, Should-Fix #4–#5)
# ---------------------------------------------------------------------------


def test_linter_blocks_failure_or_blocking_routes_targeting_completed() -> None:
    # 1. TaskStep on_fail -> COMPLETED must fail closed
    d_fail = _valid_workflow_dict()
    d_fail["steps"][0]["on_fail"] = "COMPLETED"
    rep_fail = lint_workflow(WorkflowDefinition.model_validate(d_fail))
    assert not rep_fail.valid
    assert any(i.code == "INVALID_FAILURE_ROUTE" and "on_fail" in i.path for i in rep_fail.issues)

    # 2. GateStep on_block -> COMPLETED and WaitStep on_timeout/on_cancel -> COMPLETED must fail closed
    d_block = _valid_workflow_dict()
    d_block["steps"][1]["on_block"] = "COMPLETED"
    d_block["steps"][2]["on_timeout"] = "COMPLETED"
    d_block["steps"][2]["on_cancel"] = "COMPLETED"
    rep_block = lint_workflow(WorkflowDefinition.model_validate(d_block))
    assert not rep_block.valid
    codes_and_paths = {(i.code, i.path) for i in rep_block.issues}
    assert ("INVALID_FAILURE_ROUTE", "steps[verify_gate].on_block") in codes_and_paths
    assert ("INVALID_FAILURE_ROUTE", "steps[await_review].on_timeout") in codes_and_paths
    assert ("INVALID_FAILURE_ROUTE", "steps[await_review].on_cancel") in codes_and_paths

    # 3. Indirect reachability to COMPLETED ONLY via on_block must fail NO_PATH_TO_COMPLETED
    d_indirect = _valid_workflow_dict()
    d_indirect["steps"] = [
        {
            "step_id": "start",
            "kind": "task",
            "description": "Always blocks on pass, routes to finish only on block",
            "allowed_actions": ["edit_contract"],
            "exit_checks": ["odcs.lint"],
            "max_attempts": 1,
            "on_pass": "BLOCKED",
            "on_fail": "BLOCKED",
            "on_block": "finish",
        },
        {
            "step_id": "finish",
            "kind": "gate",
            "description": "Only reachable via on_block",
            "checks": ["odcs.lint"],
            "on_pass": "COMPLETED",
            "on_fail": "BLOCKED",
            "on_block": "BLOCKED",
        },
    ]
    d_indirect["entry_step"] = "start"
    rep_indirect = lint_workflow(WorkflowDefinition.model_validate(d_indirect))
    assert not rep_indirect.valid
    assert any(i.code == "NO_PATH_TO_COMPLETED" for i in rep_indirect.issues)


def test_gate_required_operation_typed_and_contract_delivery_v1_isolates_publish() -> None:
    from semapact.governance import GovernanceOperation

    # Invalid required_operation string must be rejected by Pydantic schema
    bad = _valid_workflow_dict()
    bad["steps"][1]["required_operation"] = "banana"
    with pytest.raises(PydanticValidationError):
        WorkflowDefinition.model_validate(bad)

    # Built-in contract-delivery-v1 must NOT mix formal PUBLISH into stage_test
    service = WorkflowService()
    pinned = service.load_profile("contract-delivery-v1")
    step_map = pinned.definition.step_map()
    stage_test = step_map["stage_test"]
    assert isinstance(stage_test, GateStep)
    assert stage_test.required_operation == GovernanceOperation.DEPLOY
    assert "governance.approval" not in stage_test.checks
    assert set(stage_test.checks) == {"runtime.reconcile", "dq.datacontract"}


def test_protected_git_loader_blocks_short_ref_shadowing_env_hijack_and_non_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, main_sha = _init_git_repo_with_workflow(tmp_path)
    loader = TrustedWorkflowLoader(allowed_check_ids=frozenset(BUILTIN_CHECK_IDS))

    # 1. Forged local tag named "origin/main" pointing to a poisoned commit must NOT shadow refs/remotes/origin/main
    _git(repo, "checkout", "-b", "attacker")
    poisoned = _valid_workflow_dict()
    poisoned["workflow_id"] = "shadowed-evil"
    (repo / "workflows/delivery.yaml").write_text(
        yaml.safe_dump(poisoned, sort_keys=False), encoding="utf-8"
    )
    _git(repo, "add", "workflows/delivery.yaml")
    _git(repo, "commit", "-m", "Poisoned commit for tag shadowing")
    evil_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "origin/main", evil_sha)

    # Loading via "origin/main" must still resolve refs/remotes/origin/main (main_sha), NOT the forged tag!
    pinned = loader.load_from_protected_git_ref(repo, "origin/main", "workflows/delivery.yaml")
    assert pinned.resolved_commit_sha == main_sha
    assert pinned.definition.workflow_id == "sample-delivery-v1"

    # And evil_sha (only reachable via forged tag, not refs/remotes/origin/main) must be rejected!
    with pytest.raises(ValidationError):
        loader.load_from_protected_git_ref(repo, evil_sha, "workflows/delivery.yaml")

    # 2. Polluted GIT_DIR pointing to an attacker repo must be ignored by _run_git_bytes
    evil_repo = tmp_path / "evil_repo"
    evil_repo.mkdir()
    _git(evil_repo, "init", "-b", "main")
    _git(evil_repo, "config", "user.name", "Evil")
    _git(evil_repo, "config", "user.email", "evil@example.com")
    (evil_repo / "workflows").mkdir()
    (evil_repo / "workflows/delivery.yaml").write_text(
        yaml.safe_dump(poisoned, sort_keys=False), encoding="utf-8"
    )
    _git(evil_repo, "add", "workflows/delivery.yaml")
    _git(evil_repo, "commit", "-m", "Evil repo commit")
    monkeypatch.setenv("GIT_DIR", str(evil_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(evil_repo))

    pinned_isolated = loader.load_from_protected_git_ref(repo, "refs/heads/main", "workflows/delivery.yaml")
    assert pinned_isolated.resolved_commit_sha == main_sha
    assert pinned_isolated.definition.workflow_id == "sample-delivery-v1"
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)

    # 3. Directory named like *.yaml (Git tree object, not blob) must fail closed with blob check
    _git(repo, "checkout", "main")
    tree_dir = repo / "workflows/dir_not_blob.yaml"
    tree_dir.mkdir(parents=True)
    (tree_dir / "nested.txt").write_text("hi", encoding="utf-8")
    _git(repo, "add", "workflows/dir_not_blob.yaml/nested.txt")
    _git(repo, "commit", "-m", "Add directory named .yaml")
    with pytest.raises(ValidationError, match="blob"):
        loader.load_from_protected_git_ref(repo, "refs/heads/main", "workflows/dir_not_blob.yaml")

    # 4. Oversized blob (> 1 MiB) must fail closed before loading into YAML parser
    huge_file = repo / "workflows/huge.yaml"
    huge_file.write_bytes(b"# " + (b"a" * (1024 * 1024 + 64)) + b"\n")
    _git(repo, "add", "workflows/huge.yaml")
    _git(repo, "commit", "-m", "Add oversized workflow blob")
    with pytest.raises(ValidationError, match="size limit"):
        loader.load_from_protected_git_ref(repo, "refs/heads/main", "workflows/huge.yaml")

    # 5. Offline lint_workflow_file also enforces 1 MiB size cap
    defn_huge, rep_huge = lint_workflow_file(huge_file)
    assert defn_huge is None
    assert rep_huge.valid is False
    assert any(i.code == "WORKFLOW_FILE_TOO_LARGE" for i in rep_huge.issues)

    # 6. Git subprocess timeout must fail closed as ValidationError
    def _raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=15)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(ValidationError, match="timed out"):
        loader.load_from_protected_git_ref(repo, "refs/heads/main", "workflows/delivery.yaml")


def test_lint_profile_returns_structured_outcome_with_narrow_check_allowlist() -> None:
    narrow_service = WorkflowService(allowed_check_ids=frozenset({"odcs.lint"}))
    outcome = narrow_service.lint_profile("contract-delivery-v1")
    assert outcome.report.valid is False
    assert outcome.pinned is None
    assert outcome.definition is not None
    assert any(i.code == "UNKNOWN_CHECK_ID" for i in outcome.report.issues)


def test_linter_checks_step_budgets_and_mermaid_avoids_reserved_end_keyword() -> None:
    # Task max_attempts > budgets.max_total_attempts and Wait timeout > max_wall_time_seconds
    d = _valid_workflow_dict()
    d["budgets"]["max_total_attempts"] = 2
    d["steps"][0]["max_attempts"] = 5
    d["budgets"]["max_wall_time_seconds"] = 300
    d["steps"][2]["timeout_seconds"] = 900
    rep = lint_workflow(WorkflowDefinition.model_validate(d))
    assert not rep.valid
    budget_issues = [i for i in rep.issues if i.code == "STEP_BUDGET_EXCEEDS_WORKFLOW_BUDGET"]
    assert len(budget_issues) == 2

    # Mermaid rendering with step_id == "end" must prefix node IDs to avoid Mermaid reserved keyword
    d_end = _valid_workflow_dict()
    d_end["entry_step"] = "end"
    d_end["steps"] = [
        {
            "step_id": "end",
            "kind": "task",
            "description": "Step named end",
            "allowed_actions": ["edit_contract"],
            "exit_checks": ["odcs.lint"],
            "max_attempts": 1,
            "on_pass": "COMPLETED",
            "on_fail": "BLOCKED",
        }
    ]
    wf_end = WorkflowDefinition.model_validate(d_end)
    mermaid = render_workflow(wf_end, output_format="mermaid")
    assert '    step_end["end (task)"]' in mermaid
    assert "\n    end[" not in mermaid
    assert "step_end -->|on_pass| terminal_COMPLETED" in mermaid

