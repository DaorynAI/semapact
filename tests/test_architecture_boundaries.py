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
        "versioning",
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
