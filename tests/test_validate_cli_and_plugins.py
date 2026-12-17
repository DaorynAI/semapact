"""Deterministic tests for `semapact validate` CLI and fail-closed PluginRegistry hooks."""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from open_data_contract_standard.model import OpenDataContractStandard

from semapact.core.plugin_registry import PluginRegistry
from semapact.core.validator import ContractValidator, ValidationIssue
from semapact.exceptions import ValidationError
from semapact.governance import DecisionResult, evaluate_governance_decision
from semapact.interfaces import cli
from semapact.interfaces.outcomes import CliExitCode
from semapact.utils.yaml_utils import dump_yaml


@pytest.fixture(autouse=True)
def _isolate_plugin_registry() -> Generator[None, None, None]:
    """Reset PluginRegistry state before and after every test."""
    PluginRegistry.reset()
    yield
    PluginRegistry.reset()


def _make_contract(
    *,
    contract_id: str = "orders-contract",
    version: str = "1.0.0",
    table_name: str = "orders",
    physical_name: str | None = None,
    custom_properties: list[dict[str, Any]] | None = None,
) -> OpenDataContractStandard:
    schema_entry: dict[str, Any] = {
        "name": table_name,
        "logicalType": "object",
        "properties": [
            {"name": "order_id", "logicalType": "string", "required": True},
        ],
    }
    if physical_name is not None:
        schema_entry["physicalName"] = physical_name
    if custom_properties is not None:
        schema_entry["customProperties"] = custom_properties

    return OpenDataContractStandard.model_validate(
        {
            "apiVersion": "v3.1.0",
            "kind": "DataContract",
            "id": contract_id,
            "name": contract_id,
            "version": version,
            "status": "active",
            "schema": [schema_entry],
        }
    )


def _run_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *argv: str,
) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.argv", ["semapact", *argv])
    code = cli.main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ---------------------------------------------------------------------------
# 1. PluginRegistry: collect_hook, fail-closed, entry_points discovery
# ---------------------------------------------------------------------------


def test_collect_hook_aggregates_multiple_plugins_in_order() -> None:
    @PluginRegistry.register_hook("on_validate_contract")
    def rule_one(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        return [ValidationIssue(path="rule.one", message="first", severity="warning")]

    @PluginRegistry.register_hook("on_validate_contract")
    def rule_two(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        return [ValidationIssue(path="rule.two", message="second", severity="error")]

    results = PluginRegistry.collect_hook("on_validate_contract", _make_contract(), path="orders.yaml")
    assert [r.path for r in results] == ["rule.one", "rule.two"]
    assert [r.severity for r in results] == ["warning", "error"]


def test_collect_hook_fails_closed_when_plugin_raises() -> None:
    @PluginRegistry.register_hook("on_validate_contract")
    def broken_rule(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        raise RuntimeError("organization rule engine crashed")

    with pytest.raises(ValidationError, match="organization rule engine crashed"):
        PluginRegistry.collect_hook("on_validate_contract", _make_contract())


def test_execute_hook_keeps_existing_short_circuit_semantics() -> None:
    calls: list[str] = []

    @PluginRegistry.register_hook("on_import_complete")
    def first_hook(*args: Any, **kwargs: Any) -> str:
        calls.append("first")
        return "override"

    @PluginRegistry.register_hook("on_import_complete")
    def second_hook(*args: Any, **kwargs: Any) -> str:
        calls.append("second")
        return "ignored"

    result = PluginRegistry.execute_hook("on_import_complete")
    assert result == "override"
    assert calls == ["first"]


def test_entry_points_discovery_is_lazy_and_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    load_calls: list[str] = []

    class FakeEntryPoint:
        name = "org_rules"

        def load(self) -> Any:
            load_calls.append("loaded")

            def register(registry: type[PluginRegistry]) -> None:
                @registry.register_hook("on_validate_contract")
                def org_check(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
                    return [ValidationIssue(path="org.rule", message="discovered via entry_points", severity="warning")]

            return register

    def fake_entry_points(*, group: str) -> list[FakeEntryPoint]:
        assert group == "semapact.plugins"
        return [FakeEntryPoint()]

    monkeypatch.setattr("semapact.core.plugin_registry.importlib.metadata.entry_points", fake_entry_points)

    # First collect triggers discovery
    first = PluginRegistry.collect_hook("on_validate_contract", _make_contract())
    # Second collect must NOT reload entry points (idempotent)
    second = PluginRegistry.collect_hook("on_validate_contract", _make_contract())

    assert load_calls == ["loaded"]
    assert len(first) == 1
    assert first[0].path == "org.rule"
    assert len(second) == 1


def test_entry_points_discovery_fails_closed_on_broken_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenEntryPoint:
        name = "broken_org_pkg"

        def load(self) -> Any:
            raise ImportError("missing org dependency")

    monkeypatch.setattr(
        "semapact.core.plugin_registry.importlib.metadata.entry_points",
        lambda *, group: [BrokenEntryPoint()],
    )

    with pytest.raises(ValidationError, match="broken_org_pkg"):
        PluginRegistry.collect_hook("on_validate_contract", _make_contract())


# ---------------------------------------------------------------------------
# 2. Read-only isolation & GovernanceDecision integration
# ---------------------------------------------------------------------------


def test_on_validate_contract_receives_deep_copy_and_cannot_mutate_caller_contract() -> None:
    @PluginRegistry.register_hook("on_validate_contract")
    def mutating_plugin(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        contract.id = "hacked-id"
        if contract.schema_:
            contract.schema_[0].name = "hacked-table"
        return []

    original = _make_contract(contract_id="real-orders", table_name="orders")
    report = ContractValidator().validate(original)

    assert report.valid is True
    assert original.id == "real-orders"
    assert original.schema_ is not None
    assert original.schema_[0].name == "orders"


def test_on_validate_contract_error_blocks_governance_decision_while_warning_allows() -> None:
    base = _make_contract(contract_id="orders", version="1.0.0")
    candidate = _make_contract(contract_id="orders", version="1.0.0")

    @PluginRegistry.register_hook("on_validate_contract")
    def warning_only_rule(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        return [ValidationIssue(path="org.warn", message="advisory note", severity="warning")]

    decision_warn = evaluate_governance_decision(base, candidate)
    assert decision_warn.decision is DecisionResult.ALLOW

    @PluginRegistry.register_hook("on_validate_contract")
    def error_rule(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        return [ValidationIssue(path="delta.retention", message="retention must be >= 168h", severity="error")]

    decision_err = evaluate_governance_decision(base, candidate)
    assert decision_err.decision is DecisionResult.BLOCK
    assert decision_err.validation.valid is False


# ---------------------------------------------------------------------------
# 3. Repository-level validation (`on_validate_repo`) & `semapact validate` CLI
# ---------------------------------------------------------------------------


def test_validate_cli_directory_glob_filtering_and_json_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dump_yaml(_make_contract(contract_id="sales-orders"), tmp_path / "contracts" / "orders.yaml")
    (tmp_path / "orchestration").mkdir(parents=True)
    (tmp_path / "orchestration" / "dag.yaml").write_text("not_a_contract: true\n", encoding="utf-8")

    code, stdout, stderr = _run_cli(
        monkeypatch,
        capsys,
        "validate",
        str(tmp_path),
        "--include",
        "contracts/**/*.yaml",
        "--exclude",
        "orchestration/**",
        "--format",
        "json",
    )
    assert code == int(CliExitCode.SUCCESS), stderr
    payload = json.loads(stdout)
    assert payload["valid"] is True
    assert payload["summary"]["filesChecked"] == 1
    assert payload["summary"]["errors"] == 0
    assert payload["summary"]["warnings"] == 0
    assert len(payload["files"]) == 1
    assert payload["files"][0]["path"].endswith("contracts/orders.yaml")


def test_validate_cli_strict_mode_treats_warnings_as_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    contract_file = tmp_path / "orders.yaml"
    dump_yaml(_make_contract(contract_id="orders"), contract_file)

    @PluginRegistry.register_hook("on_validate_contract")
    def warn_rule(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        return [ValidationIssue(path="description", message="missing owner description", severity="warning")]

    # Non-strict: warnings do not fail exit code
    code_default, out_text, _ = _run_cli(monkeypatch, capsys, "validate", str(contract_file))
    assert code_default == int(CliExitCode.SUCCESS)
    assert "warning" in out_text.lower()

    # Strict: warnings return VALIDATION_FAILED (2)
    code_strict, out_json, _ = _run_cli(
        monkeypatch, capsys, "validate", str(contract_file), "--strict", "--format", "json"
    )
    assert code_strict == int(CliExitCode.VALIDATION_FAILED)
    payload = json.loads(out_json)
    assert payload["valid"] is False
    assert payload["strict"] is True
    assert payload["summary"]["warnings"] == 1


def test_on_validate_repo_detects_cross_file_duplicate_contract_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dump_yaml(_make_contract(contract_id="dup-id", table_name="t1"), tmp_path / "a.yaml")
    dump_yaml(_make_contract(contract_id="dup-id", table_name="t2"), tmp_path / "b.yaml")

    @PluginRegistry.register_hook("on_validate_repo")
    def unique_contract_ids(contracts: dict[str, OpenDataContractStandard]) -> list[ValidationIssue]:
        seen: dict[str, str] = {}
        issues: list[ValidationIssue] = []
        for file_path, model in sorted(contracts.items()):
            cid = str(model.id or "")
            if cid in seen:
                issues.append(
                    ValidationIssue(
                        path=file_path,
                        message=f"Duplicate contract id '{cid}' (already defined in {seen[cid]})",
                        severity="error",
                    )
                )
            else:
                seen[cid] = file_path
        return issues

    code, stdout, _ = _run_cli(
        monkeypatch, capsys, "validate", str(tmp_path), "--format", "json"
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)
    payload = json.loads(stdout)
    assert payload["valid"] is False
    assert len(payload["repoIssues"]) == 1
    assert "Duplicate contract id 'dup-id'" in payload["repoIssues"][0]["message"]


def test_validate_cli_reports_parse_errors_and_exits_validation_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_file = tmp_path / "broken.yaml"
    bad_file.write_text("not_odcs: true\n", encoding="utf-8")

    code, stdout, _ = _run_cli(
        monkeypatch, capsys, "validate", str(bad_file), "--format", "json"
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)
    payload = json.loads(stdout)
    assert payload["valid"] is False
    assert payload["summary"]["errors"] >= 1
    assert payload["files"][0]["valid"] is False


# ---------------------------------------------------------------------------
# 4. Adversarial, isolation, determinism & fail-closed Red tests
# ---------------------------------------------------------------------------


def test_multiple_plugins_are_isolated_from_each_others_mutations(
    tmp_path: Path,
) -> None:
    """P0: Plugin A mutating its contract/dict must not pollute Plugin B."""
    from semapact.application.services.repository_validation import validate_paths

    observed_contract_ids: list[str] = []

    @PluginRegistry.register_hook("on_validate_contract")
    def mutator_a(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        contract.id = "mutated-by-a"
        return []

    @PluginRegistry.register_hook("on_validate_contract")
    def observer_b(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
        observed_contract_ids.append(str(contract.id or ""))
        return []

    observed_repo_keys: list[list[str]] = []

    @PluginRegistry.register_hook("on_validate_repo")
    def repo_mutator_a(contracts: dict[str, OpenDataContractStandard]) -> list[ValidationIssue]:
        contracts.clear()
        return []

    @PluginRegistry.register_hook("on_validate_repo")
    def repo_observer_b(contracts: dict[str, OpenDataContractStandard]) -> list[ValidationIssue]:
        observed_repo_keys.append(sorted(contracts.keys()))
        return []

    contract_file = tmp_path / "orders.yaml"
    dump_yaml(_make_contract(contract_id="original-id"), contract_file)

    result = validate_paths([contract_file])
    assert result.valid is True
    assert observed_contract_ids == ["original-id"]
    assert len(observed_repo_keys) == 1
    assert len(observed_repo_keys[0]) == 1


def test_entry_points_discovery_is_deterministic_and_deduplicates_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0: entry_points must load in deterministic sorted order and never double-register."""
    execution_order: list[str] = []

    def _make_ep(ep_name: str, ep_value: str) -> Any:
        def _callback(contract: OpenDataContractStandard, path: str | None = None) -> list[ValidationIssue]:
            execution_order.append(ep_name)
            return []

        class _EP:
            name = ep_name
            value = ep_value

            def load(self) -> Any:
                def _register(registry: type[PluginRegistry]) -> None:
                    registry.register_hook("on_validate_contract")(_callback)

                return _register

        return _EP()

    # Deliberately unsorted order from importlib.metadata
    unsorted_eps = [_make_ep("z_plugin", "pkg.z:register"), _make_ep("a_plugin", "pkg.a:register")]
    monkeypatch.setattr(
        "semapact.core.plugin_registry.importlib.metadata.entry_points",
        lambda *, group: unsorted_eps,
    )

    PluginRegistry.discover_plugins(force=True)
    PluginRegistry.discover_plugins(force=True)
    PluginRegistry.collect_hook("on_validate_contract", _make_contract())

    assert execution_order == ["a_plugin", "z_plugin"]


def test_validate_cli_fails_closed_when_no_contract_files_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1: Validating an empty dir or typo'd --include glob must fail closed, not exit 0."""
    dump_yaml(_make_contract(contract_id="orders"), tmp_path / "contracts" / "orders.yaml")

    code, _, stderr = _run_cli(
        monkeypatch,
        capsys,
        "validate",
        str(tmp_path),
        "--include",
        "contrcats/**/*.yaml",
    )
    assert code == int(CliExitCode.VALIDATION_FAILED)
    assert "No contract files matched" in stderr


def test_validation_issue_rejects_unknown_severity_fail_closed() -> None:
    """P1: ValidationIssue must normalize valid severities and reject typos like 'warn'."""
    warn_issue = ValidationIssue(path="p", message="m", severity="WARNING")
    err_issue = ValidationIssue(path="p", message="m", severity="error")

    assert warn_issue.severity == "warning"
    assert warn_issue.is_warning is True
    assert warn_issue.is_error is False
    assert err_issue.is_error is True
    assert err_issue.is_warning is False

    with pytest.raises(ValueError, match="severity"):
        ValidationIssue(path="p", message="m", severity="warn")

