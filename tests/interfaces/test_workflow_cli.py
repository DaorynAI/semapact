"""CLI tests for `semapact workflow list-profiles`, `lint`, and `render` (#132)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from semapact.interfaces.cli import main
from semapact.interfaces.outcomes import CliExitCode


def _run_cli(argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["semapact", *argv])
    code = main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_workflow_list_profiles_text_and_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run_cli(["workflow", "list-profiles", "--output", "json"], monkeypatch, capsys)
    assert code == int(CliExitCode.SUCCESS), err
    payload = json.loads(out)
    names = [p["profile_name"] for p in payload["profiles"]]
    assert "contract-delivery-v1" in names
    assert all(p["canonical_digest"].startswith("sha256:") for p in payload["profiles"])

    code_txt, out_txt, _ = _run_cli(["workflow", "list-profiles"], monkeypatch, capsys)
    assert code_txt == int(CliExitCode.SUCCESS)
    assert "contract-delivery-v1" in out_txt


def test_workflow_lint_profile_and_file_pass_and_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run_cli(
        ["workflow", "lint", "--profile", "contract-delivery-v1", "--output", "json"],
        monkeypatch,
        capsys,
    )
    assert code == int(CliExitCode.SUCCESS), err
    payload = json.loads(out)
    assert payload["valid"] is True
    assert payload["pinned"]["source_kind"] == "installed_profile"

    # Offline file with unknown check ID fails closed with VALIDATION_FAILED (exit 2)
    bad_file = tmp_path / "bad_workflow.yaml"
    bad_file.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "workflow_id": "bad-wf",
                "version": "1.0.0",
                "description": "Invalid check ID workflow",
                "entry_step": "t1",
                "budgets": {
                    "max_total_attempts": 2,
                    "max_back_edges": 0,
                    "max_wall_time_seconds": 60,
                },
                "steps": [
                    {
                        "step_id": "t1",
                        "kind": "task",
                        "description": "Task",
                        "allowed_actions": ["edit_contract"],
                        "exit_checks": ["nonexistent.check"],
                        "max_attempts": 1,
                        "on_pass": "COMPLETED",
                        "on_fail": "BLOCKED",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    code_fail, out_fail, _ = _run_cli(
        ["workflow", "lint", "--file", str(bad_file), "--output", "json"],
        monkeypatch,
        capsys,
    )
    assert code_fail == int(CliExitCode.VALIDATION_FAILED)
    fail_payload = json.loads(out_fail)
    assert fail_payload["valid"] is False
    assert fail_payload["pinned"] is None
    assert any(i["code"] == "UNKNOWN_CHECK_ID" for i in fail_payload["issues"])


def test_workflow_render_text_json_mermaid_and_git_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for fmt in ("text", "json", "mermaid"):
        code, out, err = _run_cli(
            ["workflow", "render", "--profile", "contract-delivery-v1", "--format", fmt],
            monkeypatch,
            capsys,
        )
        assert code == int(CliExitCode.SUCCESS), err
        if fmt == "json":
            assert json.loads(out)["workflow"]["workflow_id"] == "contract-delivery-v1"
        elif fmt == "mermaid":
            assert out.startswith("flowchart TD")
        else:
            assert "contract-delivery-v1" in out

    # Real temp git repo with --git-ref + --path + --repo-root
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(repo), check=True, capture_output=True)
    wf_path = repo / "workflows" / "main.yaml"
    wf_path.parent.mkdir(parents=True)
    wf_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "workflow_id": "git-pinned-v1",
                "version": "1.0.0",
                "description": "Git pinned workflow",
                "entry_step": "s1",
                "budgets": {
                    "max_total_attempts": 3,
                    "max_back_edges": 1,
                    "max_wall_time_seconds": 600,
                },
                "steps": [
                    {
                        "step_id": "s1",
                        "kind": "task",
                        "description": "Do work",
                        "allowed_actions": ["edit_contract"],
                        "exit_checks": ["odcs.lint"],
                        "max_attempts": 2,
                        "on_pass": "COMPLETED",
                        "on_fail": "s1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "workflows/main.yaml"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    # Delete file in working tree to verify CLI reads from protected git ref!
    wf_path.unlink()

    code_git, out_git, err_git = _run_cli(
        [
            "workflow",
            "render",
            "--git-ref",
            "refs/heads/main",
            "--path",
            "workflows/main.yaml",
            "--repo-root",
            str(repo),
            "--format",
            "json",
        ],
        monkeypatch,
        capsys,
    )
    assert code_git == int(CliExitCode.SUCCESS), err_git
    parsed = json.loads(out_git)
    assert parsed["pinned"]["source_kind"] == "protected_git_ref"
    assert parsed["workflow"]["workflow_id"] == "git-pinned-v1"


def test_workflow_cli_rejects_ambiguous_or_missing_source_args(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Missing source
    code1, _, _ = _run_cli(["workflow", "lint"], monkeypatch, capsys)
    assert code1 == int(CliExitCode.VALIDATION_FAILED)

    # --git-ref without --path
    code2, _, _ = _run_cli(["workflow", "lint", "--git-ref", "refs/heads/main"], monkeypatch, capsys)
    assert code2 == int(CliExitCode.VALIDATION_FAILED)

    # Mutually exclusive --profile and --file
    code3, _, _ = _run_cli(
        ["workflow", "render", "--profile", "contract-delivery-v1", "--file", "x.yaml"],
        monkeypatch,
        capsys,
    )
    assert code3 == int(CliExitCode.VALIDATION_FAILED)

    # --path with --profile must fail closed
    code4, _, _ = _run_cli(
        ["workflow", "lint", "--profile", "contract-delivery-v1", "--path", "workflows/x.yaml"],
        monkeypatch,
        capsys,
    )
    assert code4 == int(CliExitCode.VALIDATION_FAILED)

    # --repo-root with --profile or --file must fail closed
    code5, _, _ = _run_cli(
        ["workflow", "lint", "--profile", "contract-delivery-v1", "--repo-root", "/tmp"],
        monkeypatch,
        capsys,
    )
    assert code5 == int(CliExitCode.VALIDATION_FAILED)

    code6, _, _ = _run_cli(
        ["workflow", "render", "--file", "workflows/x.yaml", "--repo-root", "/tmp"],
        monkeypatch,
        capsys,
    )
    assert code6 == int(CliExitCode.VALIDATION_FAILED)


def test_workflow_cli_lint_git_ref_structured_json_and_invalid_file_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "gitrepo_bad"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(repo), check=True, capture_output=True)

    bad_wf = repo / "workflows" / "invalid.yaml"
    bad_wf.parent.mkdir(parents=True)
    bad_wf.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "workflow_id": "bad-git-wf",
                "version": "1.0.0",
                "description": "Invalid committed workflow",
                "entry_step": "s1",
                "budgets": {
                    "max_total_attempts": 2,
                    "max_back_edges": 0,
                    "max_wall_time_seconds": 60,
                },
                "steps": [
                    {
                        "step_id": "s1",
                        "kind": "task",
                        "description": "Task",
                        "allowed_actions": ["edit_contract"],
                        "exit_checks": ["bogus.check"],
                        "max_attempts": 1,
                        "on_pass": "COMPLETED",
                        "on_fail": "BLOCKED",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "workflows/invalid.yaml"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "commit bad workflow"], cwd=str(repo), check=True, capture_output=True)

    code, out, _ = _run_cli(
        [
            "workflow",
            "lint",
            "--git-ref",
            "refs/heads/main",
            "--path",
            "workflows/invalid.yaml",
            "--repo-root",
            str(repo),
            "--output",
            "json",
        ],
        monkeypatch,
        capsys,
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)
    payload = json.loads(out)
    assert payload["valid"] is False
    assert payload["pinned"] is None
    assert any(i["code"] == "UNKNOWN_CHECK_ID" for i in payload["issues"])

    # Rendering an invalid offline file must fail closed
    code_render, _, _ = _run_cli(
        ["workflow", "render", "--file", str(bad_wf), "--format", "text"],
        monkeypatch,
        capsys,
    )
    assert code_render == int(CliExitCode.VALIDATION_FAILED)

