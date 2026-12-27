"""Executable architecture boundary and defensive-invariant tests.

Replaces prose architectural rules with deterministic AST and import checks
enforced on every test run.
"""

from __future__ import annotations

import ast
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SEMAPACT_ROOT = REPO_ROOT / "semapact"

DOMAIN_PACKAGES = frozenset(
    {
        "approval",
        "contractops",
        "deployment",
        "governance",
        "history",
        "lifecycle",
        "observation",
        "reconciliation",
        "revision",
        "runtime",
        "schema",
        "verification",
        "versioning",
        "workflow",
    }
)

FORBIDDEN_FOR_DOMAIN = frozenset({"application", "devops", "interfaces", "tui"})
PLATFORM_REGISTRY_ALLOWLIST = frozenset({"semapact/history/operational_registry.py"})

OPTIONAL_PROVIDER_DEPS = frozenset(
    {
        "azure",
        "boto3",
        "databricks",
        "deltalake",
        "duckdb",
        "great_expectations",
        "langgraph",
        "litellm",
        "networkx",
        "openai",
        "pandas",
        "pyspark",
        "s3fs",
        "sqlalchemy",
        "textual",
    }
)


def _iter_imported_modules(py_file: pathlib.Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def test_canonical_dependency_direction() -> None:
    """Domain -> application/interfaces/tui/devops/platforms and application -> interfaces/tui are forbidden."""
    violations: list[str] = []

    for py_file in sorted(SEMAPACT_ROOT.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        parts = py_file.relative_to(SEMAPACT_ROOT).parts
        pkg = parts[0] if len(parts) > 1 else ""

        for mod in _iter_imported_modules(py_file):
            if not mod.startswith("semapact."):
                continue
            target = mod.split(".")[1]

            if pkg in DOMAIN_PACKAGES and target in FORBIDDEN_FOR_DOMAIN:
                violations.append(f"{rel}: domain({pkg}) must not import {mod}")

            if (
                pkg in DOMAIN_PACKAGES
                and target == "platforms"
                and rel not in PLATFORM_REGISTRY_ALLOWLIST
            ):
                violations.append(f"{rel}: domain({pkg}) must not import {mod}")

            if pkg == "application" and target in {"interfaces", "tui"}:
                violations.append(f"{rel}: application must not import {mod}")

            if pkg == "observation" and target in {"governance", "lifecycle"}:
                violations.append(f"{rel}: observation must not import {mod}")

            if pkg == "importers" and target in {"contractops", "governance", "lifecycle"}:
                violations.append(f"{rel}: importers must not import {mod}")

    assert not violations, "Dependency boundary violations:\n" + "\n".join(violations)


def test_no_superseded_or_generic_dumping_ground_packages() -> None:
    """Greenfield surface: removed compatibility packages and generic dumping grounds must not exist."""
    forbidden_dirs = [
        SEMAPACT_ROOT / "services",
        SEMAPACT_ROOT / "models",
        SEMAPACT_ROOT / "data_models",
    ]
    existing = [p.relative_to(REPO_ROOT).as_posix() for p in forbidden_dirs if p.exists()]
    assert not existing, f"Forbidden package directories exist: {existing}"


def test_pure_governance_packages_do_not_read_wall_clock() -> None:
    """Governance, lifecycle, and contractops evaluation must not silently default from wall-clock time."""
    violations: list[str] = []
    forbidden_calls = {("date", "today"), ("datetime", "now"), ("datetime", "utcnow")}

    for pkg in ("governance", "lifecycle", "contractops"):
        for py_file in sorted((SEMAPACT_ROOT / pkg).rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if (
                        isinstance(node.func.value, ast.Name)
                        and (node.func.value.id, node.func.attr) in forbidden_calls
                    ):
                        rel = py_file.relative_to(REPO_ROOT).as_posix()
                        violations.append(
                            f"{rel}:{node.lineno}: wall-clock call {node.func.value.id}.{node.func.attr}()"
                        )

    assert not violations, "Wall-clock calls in pure governance packages:\n" + "\n".join(violations)


def test_core_imports_stay_lazy_for_optional_dependencies() -> None:
    """Importing core SemaPact packages must not eagerly import optional provider dependencies."""
    probe = (
        "import json, sys\n"
        "import semapact\n"
        "import semapact.application\n"
        "import semapact.contractops\n"
        "import semapact.deployment\n"
        "import semapact.governance\n"
        "import semapact.interfaces.cli\n"
        "import semapact.lifecycle\n"
        "import semapact.reconciliation\n"
        "import semapact.verification\n"
        "import semapact.verification.control_totals\n"
        "import semapact.verification.source_recon\n"
        "import semapact.application.services.builtin_checks\n"
        "import semapact.application.services.workflow\n"
        "import semapact.interfaces.commands.check_cmd\n"
        "import semapact.interfaces.commands.workflow_cmd\n"
        "import semapact.workflow\n"
        "loaded = sorted({m.split('.')[0] for m in sys.modules})\n"
        "print(json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    import json

    loaded = set(json.loads(proc.stdout))
    eager_optional = sorted(loaded & OPTIONAL_PROVIDER_DEPS)
    assert not eager_optional, f"Core imports eagerly loaded optional dependencies: {eager_optional}"


def test_application_models_are_frozen_and_exported() -> None:
    """Every public dataclass in semapact/application/models/*.py must be frozen and exported in __all__."""
    import dataclasses
    import importlib

    import semapact.application.models as app_models

    exported = set(getattr(app_models, "__all__", ()))
    violations: list[str] = []

    for py_file in sorted((SEMAPACT_ROOT / "application" / "models").glob("*.py")):
        if py_file.name == "__init__.py":
            continue
        mod_name = f"semapact.application.models.{py_file.stem}"
        mod = importlib.import_module(mod_name)
        for attr_name, obj in vars(mod).items():
            if attr_name.startswith("_") or not isinstance(obj, type):
                continue
            if obj.__module__ != mod_name:
                continue
            if dataclasses.is_dataclass(obj) and not obj.__dataclass_params__.frozen:
                violations.append(f"{mod_name}.{attr_name} must be frozen=True")
            if attr_name not in exported:
                violations.append(f"{mod_name}.{attr_name} missing from semapact.application.models.__all__")

    assert not violations, "Application DTO contract violations:\n" + "\n".join(violations)


def test_application_does_not_import_private_domain_symbols() -> None:
    """Application modules must consume public domain APIs, not private _-prefixed helpers."""
    violations: list[str] = []

    for py_file in sorted((SEMAPACT_ROOT / "application").rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("semapact."):
                target_pkg = node.module.split(".")[1]
                if target_pkg in DOMAIN_PACKAGES:
                    for alias in node.names:
                        if alias.name.startswith("_"):
                            violations.append(
                                f"{rel}:{node.lineno}: imports private domain symbol {node.module}.{alias.name}"
                            )

    assert not violations, "Private cross-package domain imports:\n" + "\n".join(violations)


def test_single_authority_for_odcs_yaml_parsing_in_application() -> None:
    """Application services must delegate ODCS YAML parsing to semapact.core.loader (one authority)."""
    violations: list[str] = []

    for py_file in sorted((SEMAPACT_ROOT / "application").rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "OpenDataContractStandard"
                    and node.func.attr in {"model_validate", "from_string", "from_file"}
                ):
                    violations.append(
                        f"{rel}:{node.lineno}: direct OpenDataContractStandard.{node.func.attr}() "
                        "duplicates ODCS parsing authority (use semapact.core.loader.parse_contract_text)"
                    )

    assert not violations, "Duplicate ODCS parsing in application layer:\n" + "\n".join(violations)


def test_no_duplicate_path_normalization_helpers_in_application_services() -> None:
    """Path normalization in application/services must have at most one canonical helper."""
    matches: list[str] = []
    services_dir = SEMAPACT_ROOT / "application" / "services"
    for py_file in sorted(services_dir.glob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and (
                node.name.startswith("_normalize_") and node.name.endswith("_path")
            ):
                matches.append(f"{rel}:{node.lineno}:{node.name}")

    assert len(matches) <= 1, (
        "Duplicate path normalization helpers in application/services "
        "(consolidate into one shared helper):\n" + "\n".join(matches)
    )


def test_release_classify_repo_outcome_functions_avoid_any_return_types() -> None:
    """CLI outcome resolvers in release_cmd.py must use concrete types, not Any."""
    release_cmd = SEMAPACT_ROOT / "interfaces" / "commands" / "release_cmd.py"
    tree = ast.parse(release_cmd.read_text(encoding="utf-8"), filename=str(release_cmd))
    targets = {"run_release_classify_repo_command", "resolve_classify_repo_outcome"}
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in targets:
            if node.returns is None:
                violations.append(f"{node.name}: missing return type annotation")
            else:
                ret_src = ast.unparse(node.returns)
                if "ProcessOutcome" not in ret_src:
                    violations.append(
                        f"{node.name}: return annotation {ret_src!r} must specify ProcessOutcome (not Any)"
                    )
            if node.name == "resolve_classify_repo_outcome":
                first_arg = node.args.args[0] if node.args.args else None
                ann_src = ast.unparse(first_arg.annotation) if first_arg and first_arg.annotation else ""
                if "RepositoryContractChange" not in ann_src:
                    violations.append(
                        f"{node.name}: results annotation {ann_src!r} must specify RepositoryContractChange (not Any)"
                    )

    assert not violations, "Untyped CLI outcome signatures:\n" + "\n".join(violations)


def test_no_ad_hoc_validation_severity_string_checks_outside_validator() -> None:
    """Application and governance layers must use ValidationIssue.is_warning/is_error, not raw string checks."""
    violations: list[str] = []
    for pkg in ("application", "governance"):
        for py_file in sorted((SEMAPACT_ROOT / pkg).rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Compare):
                    src = ast.unparse(node)
                    if ".severity" in src and '"warning"' in src.replace("'", '"'):
                        violations.append(
                            f"{rel}:{node.lineno}: ad-hoc severity comparison `{src}` "
                            "(use ValidationIssue.is_warning / is_error)"
                        )

    assert not violations, "Ad-hoc ValidationIssue severity string checks:\n" + "\n".join(violations)


def test_single_authority_for_verification_redaction() -> None:
    """Application services, verification submodules, and platforms must delegate redaction to verification.redaction."""
    violations: list[str] = []
    scan_dirs = (
        SEMAPACT_ROOT / "application" / "services",
        SEMAPACT_ROOT / "platforms",
        SEMAPACT_ROOT / "verification",
    )
    for scan_dir in scan_dirs:
        for py_file in sorted(scan_dir.rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            if rel == "semapact/verification/redaction.py":
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and "redact" in node.name.lower():
                    if rel == "semapact/verification/models.py" and node.name == "_validate_redacted_evidence":
                        continue
                    violations.append(
                        f"{rel}:{node.lineno}:{node.name} duplicates verification redaction authority"
                    )

    assert not violations, "Duplicate redaction helpers found:\n" + "\n".join(violations)


def test_contract_status_is_always_governed_and_never_ignored() -> None:
    """Contract lifecycle status must always remain governed and never auto-excluded."""
    from semapact.lifecycle.changes import (
        ODCS_ROOT_IGNORED_FIELDS,
        ODCS_ROOT_SPECIAL_FIELDS,
    )

    assert "status" in ODCS_ROOT_SPECIAL_FIELDS
    assert "status" not in ODCS_ROOT_IGNORED_FIELDS


def test_single_authority_for_verification_regex_constants() -> None:
    """_CHECK_ID_RE and _SHA256_RE must be defined once in semapact/verification/models.py."""
    definitions: dict[str, list[str]] = {"_CHECK_ID_RE": [], "_SHA256_RE": []}
    verification_dir = SEMAPACT_ROOT / "verification"
    for py_file in sorted(verification_dir.glob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in definitions:
                        definitions[target.id].append(f"{rel}:{node.lineno}")
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id in definitions
            ):
                definitions[node.target.id].append(f"{rel}:{node.lineno}")

    assert definitions["_CHECK_ID_RE"] == [
        loc for loc in definitions["_CHECK_ID_RE"] if loc.startswith("semapact/verification/models.py:")
    ] and len(definitions["_CHECK_ID_RE"]) == 1, (
        f"_CHECK_ID_RE must have a single definition in semapact/verification/models.py: {definitions['_CHECK_ID_RE']}"
    )
    assert definitions["_SHA256_RE"] == [
        loc for loc in definitions["_SHA256_RE"] if loc.startswith("semapact/verification/models.py:")
    ] and len(definitions["_SHA256_RE"]) == 1, (
        f"_SHA256_RE must have a single definition in semapact/verification/models.py: {definitions['_SHA256_RE']}"
    )


def test_workflow_domain_guardrails() -> None:
    """Verify semapact/workflow reuses canonical regexes, avoids wall-clock calls, and never reads worktree files in protected Git loader methods."""
    workflow_dir = SEMAPACT_ROOT / "workflow"
    violations: list[str] = []

    for py_file in sorted(workflow_dir.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            # Disallow duplicating verification regex definitions in workflow/
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in {
                        "_CHECK_ID_RE",
                        "CHECK_ID_RE",
                        "_SHA256_RE",
                        "SHA256_RE",
                    }:
                        violations.append(f"{rel}:{node.lineno} redefines {target.id}")
            # Disallow wall-clock nondeterminism inside pure workflow domain
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"now", "today", "utcnow"}:
                    violations.append(f"{rel}:{node.lineno} calls wall-clock .{node.func.attr}()")

    # Protected Git methods on TrustedWorkflowLoader must NEVER call read_bytes/read_text/open
    loader_path = workflow_dir / "loader.py"
    loader_tree = ast.parse(loader_path.read_text(encoding="utf-8"), filename=str(loader_path))
    for node in loader_tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "TrustedWorkflowLoader":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name in {
                    "load_from_protected_git_ref",
                    "lint_protected_git_ref",
                    "_read_protected_git_bytes",
                }:
                    for call in ast.walk(item):
                        if not isinstance(call, ast.Call):
                            continue
                        if isinstance(call.func, ast.Name) and call.func.id == "open":
                            violations.append(f"loader.py:{call.lineno} calls open() in {item.name}")
                        elif isinstance(call.func, ast.Attribute) and call.func.attr in {
                            "read_bytes",
                            "read_text",
                            "open",
                        }:
                            violations.append(
                                f"loader.py:{call.lineno} calls .{call.func.attr}() in {item.name}"
                            )

    assert not violations, "Workflow domain guardrails violated:\n" + "\n".join(violations)
