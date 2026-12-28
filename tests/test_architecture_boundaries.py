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


def _scan_workflow_domain_files(workflow_dir: pathlib.Path) -> list[str]:
    violations: list[str] = []
    forbidden_regex_names = {"_CHECK_ID_RE", "CHECK_ID_RE", "_SHA256_RE", "SHA256_RE"}
    for py_file in sorted(workflow_dir.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in forbidden_regex_names:
                        violations.append(f"{rel}:{node.lineno} redefines {target.id}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"now", "today", "utcnow"}
            ):
                violations.append(f"{rel}:{node.lineno} calls wall-clock .{node.func.attr}()")
    return violations


def _scan_protected_git_loader_methods(loader_path: pathlib.Path) -> list[str]:
    violations: list[str] = []
    protected_methods = {
        "load_from_protected_git_ref",
        "lint_protected_git_ref",
        "_read_protected_git_bytes",
    }
    loader_tree = ast.parse(loader_path.read_text(encoding="utf-8"), filename=str(loader_path))
    for node in loader_tree.body:
        if not (isinstance(node, ast.ClassDef) and node.name == "TrustedWorkflowLoader"):
            continue
        for item in node.body:
            if not (isinstance(item, ast.FunctionDef) and item.name in protected_methods):
                continue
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
    return violations


def test_workflow_domain_guardrails() -> None:
    """Verify semapact/workflow reuses canonical regexes, avoids wall-clock calls, and never reads worktree files in protected Git loader methods."""
    workflow_dir = SEMAPACT_ROOT / "workflow"
    violations = _scan_workflow_domain_files(workflow_dir) + _scan_protected_git_loader_methods(
        workflow_dir / "loader.py"
    )
    assert not violations, "Workflow domain guardrails violated:\n" + "\n".join(violations)


SECURITY_DOMAIN_PACKAGES = (
    "approval",
    "contractops",
    "governance",
    "verification",
    "workflow",
    "run",
)

# TODO: Harden legacy PR creator subprocess calls with explicit timeout and sanitized git env.
_LEGACY_SUBPROCESS_ALLOWLIST = frozenset({"semapact/devops/pr_creator.py"})

_SUBPROCESS_CALL_NAMES = frozenset({"run", "check_output", "check_call", "call"})

_SECRET_REDACTION_TOKENS = (
    "bearer",
    "dapi",
    "ghp_",
    "github_pat_",
    "password=",
    "api_key=",
)

_GOVERNED_ENUM_FIELDS = frozenset(
    {
        "required_operation",
        "outcome",
        "failure_class",
        "terminal_state",
        "governance_decision",
    }
)


def _is_broad_exception_handler(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    if isinstance(handler.type, ast.Name):
        return handler.type.id in {"Exception", "BaseException"}
    if isinstance(handler.type, ast.Tuple):
        return any(
            isinstance(elt, ast.Name) and elt.id in {"Exception", "BaseException"}
            for elt in handler.type.elts
        )
    return False


def _is_fail_open_literal(expr: ast.expr | None) -> bool:
    if expr is None:
        return True
    if isinstance(expr, ast.Constant):
        val = expr.value
        if val is None or isinstance(val, bool) or val == "":
            return True
        return isinstance(val, (int, float)) and val == 0
    if isinstance(expr, (ast.List, ast.Tuple)):
        return len(expr.elts) == 0
    if isinstance(expr, ast.Dict):
        return len(expr.keys) == 0
    return False


def _has_justified_fail_open_noqa(line: str) -> bool:
    marker = "# noqa: fail-open-justified"
    idx = line.find(marker)
    if idx == -1:
        return False
    reason = line[idx + len(marker) :].strip(" :-—\t")
    return bool(reason)


def _scan_fail_open_exception_handlers(source: str, rel: str) -> list[str]:
    lines = source.splitlines()
    tree = ast.parse(source, filename=rel)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler) or not _is_broad_exception_handler(node):
            continue
        header_line = lines[node.lineno - 1] if 0 < node.lineno <= len(lines) else ""
        if _has_justified_fail_open_noqa(header_line):
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Return) and _is_fail_open_literal(stmt.value):
                violations.append(
                    f"{rel}:{node.lineno}: broad except directly returns fail-open literal `{ast.unparse(stmt)}`"
                )
    return violations


def test_no_fail_open_exception_swallowing_in_security_domains() -> None:
    """Security-sensitive domains must not swallow Exception into fail-open literal returns."""
    violations: list[str] = []
    for pkg in SECURITY_DOMAIN_PACKAGES:
        pkg_dir = SEMAPACT_ROOT / pkg
        if not pkg_dir.exists():
            continue
        for py_file in sorted(pkg_dir.rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            violations.extend(
                _scan_fail_open_exception_handlers(py_file.read_text(encoding="utf-8"), rel)
            )
    assert not violations, "Fail-open exception swallowing in security domains:\n" + "\n".join(
        violations
    )


def _collect_subprocess_aliases(tree: ast.Module) -> set[str]:
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for alias in node.names:
                if alias.name in _SUBPROCESS_CALL_NAMES:
                    aliases.add(alias.asname or alias.name)
    return aliases


def _is_subprocess_call(node: ast.Call, imported_aliases: set[str]) -> bool:
    if isinstance(node.func, ast.Attribute):
        return (
            isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
            and node.func.attr in _SUBPROCESS_CALL_NAMES
        )
    return isinstance(node.func, ast.Name) and node.func.id in imported_aliases


def _call_invokes_git(call: ast.Call) -> bool:
    cmd_arg = call.args[0] if call.args else None
    if cmd_arg is None:
        for kw in call.keywords:
            if kw.arg == "args":
                cmd_arg = kw.value
                break
    if cmd_arg is None:
        return False
    for node in ast.walk(cmd_arg):
        if isinstance(node, ast.Constant) and node.value == "git":
            return True
        if isinstance(node, ast.Name) and "git" in node.id.lower():
            return True
    return False


def _is_none_constant(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _scan_subprocess_calls(source: str, rel: str) -> list[str]:
    tree = ast.parse(source, filename=rel)
    imported_aliases = _collect_subprocess_aliases(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _is_subprocess_call(node, imported_aliases)):
            continue
        kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
        if "timeout" not in kwargs or _is_none_constant(kwargs["timeout"]):
            violations.append(f"{rel}:{node.lineno}: subprocess call missing explicit timeout=")
        if _call_invokes_git(node) and ("env" not in kwargs or _is_none_constant(kwargs["env"])):
            violations.append(
                f"{rel}:{node.lineno}: git subprocess call missing explicit sanitized env="
            )
    return violations


def test_subprocess_calls_require_timeout_and_sanitized_git_env() -> None:
    """Every subprocess call must set explicit timeout=, and every git call must pass explicit env=."""
    violations: list[str] = []
    for py_file in sorted(SEMAPACT_ROOT.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        if rel in _LEGACY_SUBPROCESS_ALLOWLIST:
            continue
        violations.extend(_scan_subprocess_calls(py_file.read_text(encoding="utf-8"), rel))
    assert not violations, "Subprocess hardening violations:\n" + "\n".join(violations)


def _extract_re_compile_pattern(node: ast.Call, compile_aliases: set[str]) -> str | None:
    is_re_compile = (
        isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "re"
        and node.func.attr == "compile"
    ) or (isinstance(node.func, ast.Name) and node.func.id in compile_aliases)
    if not is_re_compile:
        return None
    pattern_expr = node.args[0] if node.args else None
    if pattern_expr is None:
        for kw in node.keywords:
            if kw.arg == "pattern":
                pattern_expr = kw.value
                break
    if isinstance(pattern_expr, ast.Constant) and isinstance(pattern_expr.value, str):
        return pattern_expr.value
    return None


def _scan_ad_hoc_secret_redaction_regexes(source: str, rel: str) -> list[str]:
    tree = ast.parse(source, filename=rel)
    compile_aliases = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "re"
        for alias in node.names
        if alias.name == "compile"
    }
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        pattern = _extract_re_compile_pattern(node, compile_aliases)
        if pattern is None:
            continue
        lowered = pattern.lower()
        matched = [tok for tok in _SECRET_REDACTION_TOKENS if tok in lowered]
        if matched:
            violations.append(
                f"{rel}:{node.lineno}: ad-hoc secret regex matching {matched} "
                "(delegate to semapact.verification.redaction)"
            )
    return violations


def test_no_ad_hoc_secret_redaction_regex_outside_redaction_module() -> None:
    """Secret-token regexes must live solely in semapact/verification/redaction.py."""
    violations: list[str] = []
    for py_file in sorted(SEMAPACT_ROOT.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        if rel == "semapact/verification/redaction.py":
            continue
        violations.extend(
            _scan_ad_hoc_secret_redaction_regexes(py_file.read_text(encoding="utf-8"), rel)
        )
    assert not violations, "Ad-hoc secret redaction regexes found:\n" + "\n".join(violations)


def _subscript_union_members(ann: ast.Subscript) -> set[str] | None:
    base_name = (
        ann.value.id
        if isinstance(ann.value, ast.Name)
        else ann.value.attr
        if isinstance(ann.value, ast.Attribute)
        else ""
    )
    if base_name == "Optional":
        inner = _annotation_union_members(ann.slice)
        return (inner | {"None"}) if inner is not None else None
    if base_name == "Annotated" and isinstance(ann.slice, ast.Tuple) and ann.slice.elts:
        return _annotation_union_members(ann.slice.elts[0])
    if base_name == "Union" and isinstance(ann.slice, ast.Tuple):
        members: set[str] = set()
        for elt in ann.slice.elts:
            part = _annotation_union_members(elt)
            if part is None:
                return None
            members |= part
        return members
    return None


def _annotation_union_members(ann: ast.expr) -> set[str] | None:
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            ann = ast.parse(ann.value, mode="eval").body
        except SyntaxError:
            return None
    if isinstance(ann, ast.Name):
        return {ann.id}
    if isinstance(ann, ast.Constant) and ann.value is None:
        return {"None"}
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        left = _annotation_union_members(ann.left)
        right = _annotation_union_members(ann.right)
        return (left | right) if left is not None and right is not None else None
    if isinstance(ann, ast.Subscript):
        return _subscript_union_members(ann)
    return None


def _is_bare_str_annotation(ann: ast.expr) -> bool:
    members = _annotation_union_members(ann)
    return members is not None and "str" in members and members <= {"str", "None"}


def _collect_class_bases(trees: list[tuple[str, ast.Module]]) -> dict[str, set[str]]:
    bases_map: dict[str, set[str]] = {}
    for _, tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            names = bases_map.setdefault(node.name, set())
            for base in node.bases:
                if isinstance(base, ast.Name):
                    names.add(base.id)
                elif isinstance(base, ast.Attribute):
                    names.add(base.attr)
    return bases_map


def _is_basemodel_subclass(
    class_name: str,
    bases_map: dict[str, set[str]],
    seen: set[str] | None = None,
) -> bool:
    visited = seen or set()
    if class_name in visited:
        return False
    visited.add(class_name)
    bases = bases_map.get(class_name, set())
    if "BaseModel" in bases:
        return True
    return any(_is_basemodel_subclass(base, bases_map, visited) for base in bases)


def _scan_governed_model_fields(
    trees: list[tuple[str, ast.Module]],
    target_rels: set[str],
) -> list[str]:
    bases_map = _collect_class_bases(trees)
    violations: list[str] = []
    for rel, tree in trees:
        if rel not in target_rels:
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.ClassDef) and _is_basemodel_subclass(node.name, bases_map)):
                continue
            for item in node.body:
                if (
                    isinstance(item, ast.AnnAssign)
                    and isinstance(item.target, ast.Name)
                    and item.target.id in _GOVERNED_ENUM_FIELDS
                    and _is_bare_str_annotation(item.annotation)
                ):
                    violations.append(
                        f"{rel}:{item.lineno}: {node.name}.{item.target.id} uses bare "
                        f"`{ast.unparse(item.annotation)}` (must use a closed Enum or Literal)"
                    )
    return violations


def test_governed_domain_fields_use_closed_enums_or_literals() -> None:
    """Governed Pydantic model fields in domain packages must use closed Enums or Literals, not bare str."""
    all_trees: list[tuple[str, ast.Module]] = []
    target_rels: set[str] = set()
    target_pkgs = DOMAIN_PACKAGES | {"run"}
    for py_file in sorted(SEMAPACT_ROOT.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        all_trees.append((rel, tree))
        parts = py_file.relative_to(SEMAPACT_ROOT).parts
        if len(parts) > 1 and parts[0] in target_pkgs:
            target_rels.add(rel)
    violations = _scan_governed_model_fields(all_trees, target_rels)
    assert not violations, "Bare str annotations on governed domain fields:\n" + "\n".join(
        violations
    )


def test_ast_guardrail_scanners_catch_violations_and_allow_safe_patterns() -> None:
    """Verify the 4 anti-regression AST scanners fail closed on violations and accept valid code."""
    bad_fail_open = (
        "def f():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        return None\n"
        "def g():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:  # noqa: fail-open-justified\n"
        "        return []\n"
    )
    assert len(_scan_fail_open_exception_handlers(bad_fail_open, "x.py")) == 2

    ok_fail_open = (
        "def f():\n"
        "    try:\n"
        "        return 2\n"
        "    except Exception:  # noqa: fail-open-justified: non-security fallback\n"
        "        return None\n"
        "def g():\n"
        "    try:\n"
        "        return 2\n"
        "    except Exception:\n"
        "        return 1\n"
    )
    assert _scan_fail_open_exception_handlers(ok_fail_open, "x.py") == []

    bad_subprocess = (
        "import subprocess\n"
        "subprocess.run(['git', 'status'])\n"
        "subprocess.check_output(['ls'], timeout=None)\n"
    )
    sub_hits = _scan_subprocess_calls(bad_subprocess, "x.py")
    assert len(sub_hits) == 3  # git missing timeout + env, ls timeout=None

    ok_subprocess = (
        "import subprocess\n"
        "subprocess.run([git_bin, 'status'], env=clean_env, timeout=10)\n"
        "subprocess.run(['echo', 'hi'], timeout=5)\n"
    )
    assert _scan_subprocess_calls(ok_subprocess, "x.py") == []

    bad_regex = "import re\nR = re.compile(r'Bearer\\s+\\S+')\n"
    assert len(_scan_ad_hoc_secret_redaction_regexes(bad_regex, "x.py")) == 1
    ok_regex = "import re\nR = re.compile(r'^[a-z0-9_-]+$')\n"
    assert _scan_ad_hoc_secret_redaction_regexes(ok_regex, "x.py") == []

    bad_model = (
        "from typing import Annotated, Optional\n"
        "class MyBase(BaseModel): pass\n"
        "class Bad(MyBase):\n"
        "    outcome: str\n"
        "    required_operation: str | None = None\n"
        "    terminal_state: Optional[str] = None\n"
        "    failure_class: Annotated[str, Field()] = 'none'\n"
    )
    bad_tree = ast.parse(bad_model, filename="m.py")
    assert len(_scan_governed_model_fields([("m.py", bad_tree)], {"m.py"})) == 4

    ok_model = (
        "class MyBase(BaseModel): pass\n"
        "class Good(MyBase):\n"
        "    outcome: CheckOutcome\n"
        "    required_operation: GovernanceOperation | None = None\n"
        "    terminal_state: Literal['COMPLETED', 'FAILED'] = 'COMPLETED'\n"
    )
    ok_tree = ast.parse(ok_model, filename="m.py")
    assert _scan_governed_model_fields([("m.py", ok_tree)], {"m.py"}) == []

