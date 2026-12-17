"""Deterministic tests for Git-ref Governance Gate in `release classify-repo`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from open_data_contract_standard.model import OpenDataContractStandard

from semapact.exceptions import ValidationError
from semapact.interfaces import cli
from semapact.interfaces.outcomes import CliExitCode
from semapact.utils.yaml_utils import dump_yaml


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@semapact.local")
    _git(repo, "config", "user.name", "SemaPact Test")


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _make_contract(
    *,
    contract_id: str = "orders-contract",
    version: str = "1.0.0",
    status: str = "active",
    description_usage: str = "Initial usage",
    columns: list[dict[str, Any]] | None = None,
) -> OpenDataContractStandard:
    props = columns if columns is not None else [
        {"name": "order_id", "logicalType": "string", "required": True},
        {"name": "amount", "logicalType": "number", "required": False},
    ]
    payload: dict[str, Any] = {
        "apiVersion": "v3.1.0",
        "kind": "DataContract",
        "id": contract_id,
        "name": contract_id,
        "version": version,
        "status": status,
        "description": {"usage": description_usage},
        "schema": [
            {
                "name": "orders",
                "logicalType": "object",
                "properties": props,
            }
        ],
    }
    return OpenDataContractStandard.model_validate(payload)


def _run_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.argv", ["semapact", *argv])
    code = cli.main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ---------------------------------------------------------------------------
# 1. Read-only Git adapter tests
# ---------------------------------------------------------------------------


def test_git_diff_adapter_lists_only_changed_and_untracked_files(tmp_path: Path) -> None:
    from semapact.application.services.git_diff import (
        list_changed_files_against_ref,
        read_file_at_ref,
        verify_git_ref,
    )

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "contracts").mkdir()
    (repo / "contracts" / "unchanged.yaml").write_text("unchanged: true\n", encoding="utf-8")
    (repo / "contracts" / "modified.yaml").write_text("v: 1\n", encoding="utf-8")
    (repo / "contracts" / "deleted.yaml").write_text("v: 1\n", encoding="utf-8")
    base_sha = _commit_all(repo, "initial")

    assert verify_git_ref(repo, "main") == base_sha

    # Modify, delete, add staged, add untracked
    (repo / "contracts" / "modified.yaml").write_text("v: 2\n", encoding="utf-8")
    (repo / "contracts" / "deleted.yaml").unlink()
    (repo / "contracts" / "staged_new.yaml").write_text("v: 1\n", encoding="utf-8")
    _git(repo, "add", "contracts/staged_new.yaml")
    (repo / "contracts" / "untracked_new.yaml").write_text("v: 1\n", encoding="utf-8")

    changed = list_changed_files_against_ref(repo, "main")
    by_path = {entry.path: entry.status for entry in changed}

    assert "contracts/unchanged.yaml" not in by_path
    assert by_path == {
        "contracts/deleted.yaml": "D",
        "contracts/modified.yaml": "M",
        "contracts/staged_new.yaml": "A",
        "contracts/untracked_new.yaml": "A",
    }
    assert read_file_at_ref(repo, "main", "contracts/modified.yaml") == "v: 1\n"


def test_git_diff_adapter_rejects_invalid_ref_and_option_injection(tmp_path: Path) -> None:
    from semapact.application.services.git_diff import verify_git_ref

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _commit_all(repo, "init")

    with pytest.raises(ValidationError):
        verify_git_ref(repo, "nonexistent-ref")

    with pytest.raises(ValidationError):
        verify_git_ref(repo, "--help")

    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()
    with pytest.raises(ValidationError):
        verify_git_ref(non_repo, "HEAD")


# ---------------------------------------------------------------------------
# 2. Glob path filtering tests
# ---------------------------------------------------------------------------


def test_glob_filtering_in_root_mode_skips_non_matching_invalid_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base_root = tmp_path / "base"
    cand_root = tmp_path / "candidate"

    base_contract = _make_contract(contract_id="sales-orders")
    cand_contract = _make_contract(contract_id="sales-orders", description_usage="Updated usage")

    dump_yaml(base_contract, base_root / "contracts" / "sales" / "orders.yaml")
    dump_yaml(cand_contract, cand_root / "contracts" / "sales" / "orders.yaml")

    # Non-ODCS YAML in excluded / non-included paths must not fail parsing
    (base_root / "orchestration").mkdir(parents=True)
    (cand_root / "orchestration").mkdir(parents=True)
    (base_root / "orchestration" / "dag.yaml").write_text("dag_id: my_dag\n", encoding="utf-8")
    (cand_root / "orchestration" / "dag.yaml").write_text("dag_id: my_dag_v2\n", encoding="utf-8")

    (base_root / "contracts" / "legacy").mkdir(parents=True)
    (cand_root / "contracts" / "legacy").mkdir(parents=True)
    (base_root / "contracts" / "legacy" / "old.yaml").write_text(":::invalid yaml:::\n", encoding="utf-8")
    (cand_root / "contracts" / "legacy" / "old.yaml").write_text(":::invalid yaml:::\n", encoding="utf-8")

    code, stdout, stderr = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-root",
        str(base_root),
        "--candidate-root",
        str(cand_root),
        "--include",
        "contracts/**/*.yaml",
        "--exclude",
        "contracts/legacy/**",
    )
    assert code == 0, stderr
    payload = json.loads(stdout)
    assert [item["contract_repo_path"] for item in payload["contracts"]] == [
        "contracts/sales/orders.yaml"
    ]
    assert payload["contracts"][0]["status"] == "changed"


def test_glob_filtering_in_git_base_ref_mode_ignores_orchestration_and_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    dump_yaml(_make_contract(contract_id="orders"), repo / "contracts" / "orders.yaml")
    dump_yaml(_make_contract(contract_id="unchanged"), repo / "contracts" / "unchanged.yaml")
    (repo / "orchestration").mkdir(parents=True)
    (repo / "orchestration" / "pipeline.yaml").write_text("steps: [a]\n", encoding="utf-8")
    (repo / "legacy").mkdir(parents=True)
    (repo / "legacy" / "old.yml").write_text("not: odcs\n", encoding="utf-8")
    _commit_all(repo, "base commit")

    # Modify contracts/orders.yaml, orchestration/pipeline.yaml, legacy/old.yml, and README.md
    dump_yaml(
        _make_contract(contract_id="orders", description_usage="Refined usage"),
        repo / "contracts" / "orders.yaml",
    )
    (repo / "orchestration" / "pipeline.yaml").write_text("steps: [a, b]\n", encoding="utf-8")
    (repo / "legacy" / "old.yml").write_text("still_not: odcs\n", encoding="utf-8")
    (repo / "README.md").write_text("# Updated\n", encoding="utf-8")

    code, stdout, stderr = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-ref",
        "main",
        "--repository-root",
        str(repo),
        "--include",
        "contracts/**/*.yaml",
        "--exclude",
        "orchestration/**",
        "--exclude",
        "legacy/**",
    )
    assert code == 0, stderr
    payload = json.loads(stdout)
    # Only changed matching contract is evaluated (unchanged.yaml is skipped in O(changes))
    assert [item["contract_repo_path"] for item in payload["contracts"]] == [
        "contracts/orders.yaml"
    ]
    assert payload["contracts"][0]["status"] == "changed"


# ---------------------------------------------------------------------------
# 3. CLI mutual exclusivity & --fail-on exit codes
# ---------------------------------------------------------------------------


def test_cli_rejects_mixed_base_ref_and_root_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-ref",
        "main",
        "--base-root",
        str(tmp_path),
        "--candidate-root",
        str(tmp_path),
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)


def test_cli_fail_on_exit_codes_across_allow_minor_breaking_and_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    base = _make_contract(contract_id="orders", version="1.0.0")
    dump_yaml(base, repo / "contracts" / "orders.yaml")
    _commit_all(repo, "base")

    # 1) Non-breaking minor change (additive column -> REVIEW, breaking=False)
    minor_cand = _make_contract(
        contract_id="orders",
        version="1.0.0",
        columns=[
            {"name": "order_id", "logicalType": "string", "required": True},
            {"name": "amount", "logicalType": "number", "required": False},
            {"name": "currency", "logicalType": "string", "required": False},
        ],
    )
    dump_yaml(minor_cand, repo / "contracts" / "orders.yaml")

    code, out, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "none",
    )
    assert code == int(CliExitCode.SUCCESS)
    assert json.loads(out)["contracts"][0]["governanceDecision"]["decision"] == "REVIEW"

    code, _, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "block",
    )
    assert code == int(CliExitCode.SUCCESS)

    code, _, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "breaking",
    )
    assert code == int(CliExitCode.SUCCESS)

    code, out, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "review",
    )
    assert code == int(CliExitCode.REVIEW_REQUIRED)
    assert json.loads(out)["contracts"][0]["contract_repo_path"] == "contracts/orders.yaml"

    # 2) Breaking change (removed column -> REVIEW, breaking=True)
    breaking_cand = _make_contract(
        contract_id="orders",
        version="1.0.0",
        columns=[
            {"name": "order_id", "logicalType": "string", "required": True},
        ],
    )
    dump_yaml(breaking_cand, repo / "contracts" / "orders.yaml")

    code, _, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "block",
    )
    assert code == int(CliExitCode.SUCCESS)

    code, out, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "breaking",
    )
    assert code == int(CliExitCode.REVIEW_REQUIRED)
    assert json.loads(out)["contracts"][0]["governanceDecision"]["breaking"] is True

    code, _, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "review",
    )
    assert code == int(CliExitCode.REVIEW_REQUIRED)

    # 3) BLOCK decision (version tampered in candidate -> BLOCK)
    blocked_cand = _make_contract(contract_id="orders", version="2.0.0")
    dump_yaml(blocked_cand, repo / "contracts" / "orders.yaml")

    for mode in ("block", "breaking", "review"):
        code, out, _ = _run_cli(
            monkeypatch, capsys, "release", "classify-repo",
            "--base-ref", "main", "--repository-root", str(repo), "--fail-on", mode,
        )
        assert code == int(CliExitCode.GOVERNANCE_BLOCKED), f"Expected BLOCK for --fail-on {mode}"
        assert json.loads(out)["contracts"][0]["status"] == "blocked"


# ---------------------------------------------------------------------------
# 4. Corrupted Base contract repair edge case
# ---------------------------------------------------------------------------


def test_corrupted_base_contract_repaired_by_valid_candidate_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    (repo / "contracts").mkdir(parents=True)
    # Corrupted ODCS base committed on main
    (repo / "contracts" / "broken.yaml").write_text(
        yaml.safe_dump({"apiVersion": "v2.0.0", "kind": "NotODCS", "unknownField": 123}),
        encoding="utf-8",
    )
    _commit_all(repo, "commit corrupted base contract")

    # Repair PR replaces with valid ODCS contract
    repaired = _make_contract(contract_id="repaired-orders", version="1.0.0")
    dump_yaml(repaired, repo / "contracts" / "broken.yaml")

    for fail_on in ("none", "block", "review", "breaking"):
        code, stdout, stderr = _run_cli(
            monkeypatch,
            capsys,
            "release",
            "classify-repo",
            "--base-ref",
            "main",
            "--repository-root",
            str(repo),
            "--fail-on",
            fail_on,
        )
        assert code == int(CliExitCode.SUCCESS), stderr
        payload = json.loads(stdout)
        assert len(payload["contracts"]) == 1
        item = payload["contracts"][0]
        assert item["contract_repo_path"] == "contracts/broken.yaml"
        assert item["status"] == "repaired"
        assert item["contract_id"] == "repaired-orders"
        assert item["candidate_version"] == "1.0.0"
        assert item["governance_decision"] is None
        assert item["required_bump"] is None
        assert item["warnings"]


def test_corrupted_base_with_invalid_candidate_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    (repo / "contracts").mkdir(parents=True)
    (repo / "contracts" / "broken.yaml").write_text(":::corrupted_base:::\n", encoding="utf-8")
    _commit_all(repo, "commit corrupted base")

    # Candidate is ALSO invalid ODCS -> must fail closed!
    (repo / "contracts" / "broken.yaml").write_text("still_invalid: true\n", encoding="utf-8")

    code, _, stderr = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-ref",
        "main",
        "--repository-root",
        str(repo),
        "--fail-on",
        "none",
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)
    assert "broken.yaml" in stderr


def test_removed_corrupted_base_contract_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    (repo / "contracts").mkdir(parents=True)
    (repo / "contracts" / "corrupt.yaml").write_text("not_odcs: true\n", encoding="utf-8")
    _commit_all(repo, "commit corrupt yaml")

    (repo / "contracts" / "corrupt.yaml").unlink()

    code, stdout, stderr = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-ref",
        "main",
        "--repository-root",
        str(repo),
    )
    assert code == int(CliExitCode.SUCCESS), stderr
    payload = json.loads(stdout)
    assert len(payload["contracts"]) == 1
    assert payload["contracts"][0]["status"] == "removed"
    assert payload["contracts"][0]["warnings"]


def test_committed_pr_branch_rename_and_untouched_corrupt_file_is_o_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    (repo / "contracts").mkdir(parents=True)
    dump_yaml(_make_contract(contract_id="legacy-name"), repo / "contracts" / "old.yaml")
    # Untouched corrupted YAML on main should never be read in O(changes) mode
    (repo / "contracts" / "untouched_corrupt.yaml").write_text(":::never_touched:::\n", encoding="utf-8")
    _commit_all(repo, "base commit")

    _git(repo, "checkout", "-b", "feature/rename-contract")
    _git(repo, "mv", "contracts/old.yaml", "contracts/new.yaml")
    _commit_all(repo, "rename contract")

    code, stdout, stderr = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-ref",
        "main",
        "--repository-root",
        str(repo),
    )
    assert code == int(CliExitCode.SUCCESS), stderr
    payload = json.loads(stdout)
    by_path = {item["contract_repo_path"]: item["status"] for item in payload["contracts"]}
    assert by_path == {
        "contracts/new.yaml": "added",
        "contracts/old.yaml": "removed",
    }


def test_valid_base_with_invalid_candidate_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    dump_yaml(_make_contract(contract_id="orders"), repo / "contracts" / "orders.yaml")
    _commit_all(repo, "valid base")

    (repo / "contracts" / "orders.yaml").write_text("invalid_field: true\n", encoding="utf-8")

    code, _, stderr = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-ref",
        "main",
        "--repository-root",
        str(repo),
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)
    assert "orders.yaml" in stderr


def test_cli_rejects_incomplete_root_or_missing_mode_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code_empty, _, _ = _run_cli(monkeypatch, capsys, "release", "classify-repo")
    assert code_empty == int(CliExitCode.VALIDATION_FAILED)

    code_partial, _, _ = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-root",
        str(tmp_path),
    )
    assert code_partial == int(CliExitCode.VALIDATION_FAILED)


def test_matches_path_filters_globstar_semantics() -> None:
    from semapact.application.services.repository_classification import (
        matches_path_filters,
    )

    assert matches_path_filters("contracts/orders.yaml", include=("contracts/**/*.yaml",))
    assert matches_path_filters("contracts/a/b/orders.yaml", include=("contracts/**/*.yaml",))
    assert not matches_path_filters("other/contracts/orders.yaml", include=("contracts/**/*.yaml",))
    assert matches_path_filters("orders.yaml", include=("*.yaml",))
    assert not matches_path_filters("contracts/orders.yaml", include=("*.yaml",))
    assert not matches_path_filters("orchestration/dag.yaml", exclude=("orchestration/**",))
    assert matches_path_filters("orchestration_v2/dag.yaml", exclude=("orchestration/**",))


# ---------------------------------------------------------------------------
# 5. First-principles audit guardrails (P0/P1 invariants)
# ---------------------------------------------------------------------------


def test_git_base_ref_uses_merge_base_when_main_advances_ahead_of_pr_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P0: Advancing main after branching must not cause unrelated reverse diffs in a PR."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    dump_yaml(_make_contract(contract_id="orders"), repo / "contracts" / "orders.yaml")
    dump_yaml(_make_contract(contract_id="billing"), repo / "contracts" / "billing.yaml")
    _commit_all(repo, "initial main")

    # PR branch modifies only contracts/orders.yaml (non-breaking description edit)
    _git(repo, "checkout", "-b", "feature/pr-orders-doc")
    dump_yaml(
        _make_contract(contract_id="orders", description_usage="PR doc update"),
        repo / "contracts" / "orders.yaml",
    )
    _commit_all(repo, "pr change")

    # Meanwhile, main advances with unrelated commits (new contract + additive column on billing)
    _git(repo, "checkout", "main")
    dump_yaml(_make_contract(contract_id="main-only"), repo / "contracts" / "main_only.yaml")
    dump_yaml(
        _make_contract(
            contract_id="billing",
            columns=[
                {"name": "order_id", "logicalType": "string", "required": True},
                {"name": "amount", "logicalType": "number", "required": False},
                {"name": "tax", "logicalType": "number", "required": False},
            ],
        ),
        repo / "contracts" / "billing.yaml",
    )
    _commit_all(repo, "unrelated main advance")

    # Back on PR branch, classify against main must ONLY see orders.yaml (not reverse diffs from main)
    _git(repo, "checkout", "feature/pr-orders-doc")
    code, stdout, stderr = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-ref",
        "main",
        "--repository-root",
        str(repo),
        "--fail-on",
        "breaking",
    )
    assert code == int(CliExitCode.SUCCESS), stderr
    payload = json.loads(stdout)
    assert [item["contract_repo_path"] for item in payload["contracts"]] == [
        "contracts/orders.yaml"
    ]
    assert payload["contracts"][0]["status"] == "changed"


def test_deleting_governed_contract_fails_breaking_and_review_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P0: Deleting a valid governed contract must not bypass --fail-on breaking/review."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    dump_yaml(_make_contract(contract_id="orders"), repo / "contracts" / "orders.yaml")
    _commit_all(repo, "base")

    (repo / "contracts" / "orders.yaml").unlink()

    code_none, out_none, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "none",
    )
    assert code_none == int(CliExitCode.SUCCESS)
    assert json.loads(out_none)["contracts"][0]["status"] == "removed"

    code_breaking, _, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "breaking",
    )
    assert code_breaking == int(CliExitCode.REVIEW_REQUIRED)

    code_review, _, _ = _run_cli(
        monkeypatch, capsys, "release", "classify-repo",
        "--base-ref", "main", "--repository-root", str(repo), "--fail-on", "review",
    )
    assert code_review == int(CliExitCode.REVIEW_REQUIRED)


def test_git_base_ref_resolves_repo_and_ref_once_not_per_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1: Git toplevel/ref resolution must be O(1), not repeated per changed file."""
    import semapact.application.services.git_diff as git_diff_mod
    from semapact.application.services.repository_classification import (
        classify_contracts_against_git_ref,
    )

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    for idx in range(4):
        dump_yaml(
            _make_contract(contract_id=f"c-{idx}"),
            repo / "contracts" / f"c_{idx}.yaml",
        )
    _commit_all(repo, "base")

    for idx in range(4):
        dump_yaml(
            _make_contract(contract_id=f"c-{idx}", description_usage=f"updated {idx}"),
            repo / "contracts" / f"c_{idx}.yaml",
        )

    git_invocations: list[list[str]] = []
    real_run = git_diff_mod.subprocess.run

    def _spy_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        git_invocations.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(git_diff_mod.subprocess, "run", _spy_run)

    results = classify_contracts_against_git_ref(base_ref="main", repository_root=repo)
    assert len(results) == 4
    rev_parse_calls = [cmd for cmd in git_invocations if "rev-parse" in cmd]
    assert len(rev_parse_calls) <= 2, f"Expected O(1) rev-parse calls, got {len(rev_parse_calls)}: {rev_parse_calls}"


def test_non_utf8_corrupted_base_repaired_by_valid_candidate_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1: Non-UTF-8 corrupted base bytes repaired by valid ODCS must emit repaired, not RUNTIME_ERROR."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    (repo / "contracts").mkdir(parents=True)
    (repo / "contracts" / "binary_corrupt.yaml").write_bytes(b"\xff\xfe\x00not valid utf8")
    _commit_all(repo, "commit binary-corrupted base")

    dump_yaml(
        _make_contract(contract_id="repaired-binary", version="1.0.0"),
        repo / "contracts" / "binary_corrupt.yaml",
    )

    code, stdout, stderr = _run_cli(
        monkeypatch,
        capsys,
        "release",
        "classify-repo",
        "--base-ref",
        "main",
        "--repository-root",
        str(repo),
        "--fail-on",
        "breaking",
    )
    assert code == int(CliExitCode.SUCCESS), stderr
    payload = json.loads(stdout)
    assert len(payload["contracts"]) == 1
    assert payload["contracts"][0]["status"] == "repaired"
    assert payload["contracts"][0]["warnings"]


