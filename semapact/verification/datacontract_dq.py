"""Delegated datacontract-cli>=1.2.0 data-quality execution adapter.

Enforces minimum upstream version/signature compatibility, forces quality-only
execution with failed-row samples disabled, captures and redacts runner stdio
through the single-authority verification redaction pipeline, and verifies
declared-vs-executed quality rule alignment (fail closed on silent skipping).
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import inspect
import io
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
)

from semapact.verification.models import (
    CheckFailureClass,
    CheckOutcome,
    FeedbackPointer,
)
from semapact.verification.redaction import redact_text
from semapact.verification.registry import RawCheckOutcome

MIN_DATACONTRACT_CLI_VERSION: tuple[int, int, int] = (1, 2, 0)

_SEMVER_PREFIX_RE = re.compile(r"^\s*(\d+)\.(\d+)(?:\.(\d+))?")
_VALID_CHECK_RESULTS: frozenset[str] = frozenset(
    {"passed", "warning", "failed", "error", "info", "unknown"}
)


@dataclass(frozen=True)
class DataContractCLICompatibility:
    """Result of verifying installed datacontract-cli version and API contract."""

    compatible: bool
    version: str | None
    reason: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True)
class DeclaredQualityRule:
    """One executable ODCS quality rule extracted from a governed contract."""

    schema_name: str
    field_name: str | None
    location: str
    quality_id: str | None
    rule_type: str
    metric: str | None = None


@dataclass(frozen=True)
class DataContractDQConfig:
    """Immutable configuration for one delegated datacontract-cli DQ execution."""

    server: str | None = None
    schema_name: str = "all"
    filters: Mapping[str, str] | None = None
    filter_expr: str | None = None
    data_slice: str | None = None
    quality_ids: tuple[str, ...] = ()
    extra_init_kwargs: Mapping[str, Any] = field(default_factory=dict)


def parse_version_tuple(raw_version: str) -> tuple[int, int, int] | None:
    """Parse leading major.minor[.patch] version tuple from a package version string."""
    if not isinstance(raw_version, str):
        return None
    match = _SEMVER_PREFIX_RE.match(raw_version)
    if match is None:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    return (major, minor, patch)


def _default_version_getter() -> str:
    return importlib.metadata.version("datacontract-cli")


def _default_datacontract_cls() -> type[Any]:
    from datacontract.data_contract import DataContract

    return DataContract


def verify_datacontract_cli_compatibility(
    *,
    version_getter: Callable[[], str] | None = None,
    datacontract_cls: type[Any] | None = None,
    require_filters: bool = False,
    require_filter_expr: bool = False,
    require_quality_ids: bool = False,
) -> DataContractCLICompatibility:
    """Fail-closed check that datacontract-cli meets >=1.2.0 and required API kwargs."""
    getter = version_getter or _default_version_getter
    try:
        installed_version = getter()
    except Exception as exc:
        return DataContractCLICompatibility(
            compatible=False,
            version=None,
            reason=f"Unable to determine installed datacontract-cli version: {exc}",
            reason_code="DATACONTRACT_CLI_VERSION_UNSUPPORTED",
        )

    parsed = parse_version_tuple(installed_version)
    min_ver_str = ".".join(str(part) for part in MIN_DATACONTRACT_CLI_VERSION)
    if parsed is None:
        return DataContractCLICompatibility(
            compatible=False,
            version=str(installed_version),
            reason=(
                f"Unparseable datacontract-cli version {installed_version!r}; "
                f"expected >= {min_ver_str}"
            ),
            reason_code="DATACONTRACT_CLI_VERSION_UNSUPPORTED",
        )
    if parsed < MIN_DATACONTRACT_CLI_VERSION:
        return DataContractCLICompatibility(
            compatible=False,
            version=installed_version,
            reason=(
                f"Installed datacontract-cli version '{installed_version}' is below "
                f"minimum supported version '>={min_ver_str}'"
            ),
            reason_code="DATACONTRACT_CLI_VERSION_UNSUPPORTED",
        )

    try:
        dc_cls = datacontract_cls or _default_datacontract_cls()
        sig = inspect.signature(dc_cls.__init__)
    except Exception as exc:
        return DataContractCLICompatibility(
            compatible=False,
            version=installed_version,
            reason=f"Unable to inspect DataContract.__init__ signature: {exc}",
            reason_code="DATACONTRACT_CLI_API_INCOMPATIBLE",
        )

    params = sig.parameters
    has_var_kw = any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    required_params = ["data_contract", "check_categories", "include_failed_samples"]
    if require_filters:
        required_params.append("filters")
    if require_filter_expr:
        required_params.append("filter")
    if require_quality_ids:
        required_params.append("quality_ids")

    if not has_var_kw:
        missing = [name for name in required_params if name not in params]
        if missing:
            return DataContractCLICompatibility(
                compatible=False,
                version=installed_version,
                reason=(
                    "Installed DataContract.__init__ is missing required parameter(s): "
                    + ", ".join(sorted(missing))
                ),
                reason_code="DATACONTRACT_CLI_API_INCOMPATIBLE",
            )

    if not callable(getattr(dc_cls, "test", None)):
        return DataContractCLICompatibility(
            compatible=False,
            version=installed_version,
            reason="Installed DataContract class does not expose callable test()",
            reason_code="DATACONTRACT_CLI_API_INCOMPATIBLE",
        )

    return DataContractCLICompatibility(
        compatible=True,
        version=installed_version,
    )


def extract_declared_executable_quality_rules(
    contract: OpenDataContractStandard,
    *,
    schema_name: str = "all",
    quality_ids: Sequence[str] = (),
) -> tuple[DeclaredQualityRule, ...]:
    """Extract all declared executable ODCS quality rules in deterministic order.

    Excludes prose-only ``type="text"`` rules because they are non-executable documentation.
    """
    target_schema = schema_name.strip().casefold() if schema_name else "all"
    allowed_ids = {qid.strip() for qid in quality_ids if qid and qid.strip()}

    extracted: list[DeclaredQualityRule] = []
    for schema_idx, schema_obj in enumerate(contract.schema_ or ()):
        if not isinstance(schema_obj, SchemaObject):
            continue
        resolved_schema = str(schema_obj.name or f"schema_{schema_idx}").strip()
        if target_schema != "all" and resolved_schema.casefold() != target_schema:
            continue

        schema_loc = f"schema[{resolved_schema}]"
        _collect_rules(
            extracted,
            rules=schema_obj.quality or (),
            schema_name=resolved_schema,
            field_name=None,
            base_location=f"{schema_loc}.quality",
            allowed_ids=allowed_ids,
        )
        for prop in schema_obj.properties or ():
            _collect_property_rules(
                extracted,
                prop=prop,
                schema_name=resolved_schema,
                parent_field=None,
                parent_location=schema_loc,
                allowed_ids=allowed_ids,
            )

    return tuple(
        sorted(
            extracted,
            key=lambda item: (
                item.schema_name.casefold(),
                "" if item.field_name is None else item.field_name.casefold(),
                item.quality_id or "",
                item.location,
            ),
        )
    )


def _collect_property_rules(
    out: list[DeclaredQualityRule],
    *,
    prop: SchemaProperty,
    schema_name: str,
    parent_field: str | None,
    parent_location: str,
    allowed_ids: set[str],
) -> None:
    prop_name = str(prop.name or "").strip() or "unnamed"
    qualified_field = f"{parent_field}.{prop_name}" if parent_field else prop_name
    prop_loc = f"{parent_location}.properties[{prop_name}]"

    _collect_rules(
        out,
        rules=prop.quality or (),
        schema_name=schema_name,
        field_name=qualified_field,
        base_location=f"{prop_loc}.quality",
        allowed_ids=allowed_ids,
    )

    for nested in prop.properties or ():
        _collect_property_rules(
            out,
            prop=nested,
            schema_name=schema_name,
            parent_field=qualified_field,
            parent_location=prop_loc,
            allowed_ids=allowed_ids,
        )

    if prop.items is not None:
        _collect_property_rules(
            out,
            prop=prop.items,
            schema_name=schema_name,
            parent_field=f"{qualified_field}[]",
            parent_location=f"{prop_loc}.items",
            allowed_ids=allowed_ids,
        )


def _collect_rules(
    out: list[DeclaredQualityRule],
    *,
    rules: Sequence[DataQuality | None],
    schema_name: str,
    field_name: str | None,
    base_location: str,
    allowed_ids: set[str],
) -> None:
    for idx, rule in enumerate(rules):
        if rule is None:
            continue
        rule_type = _resolve_rule_type(rule)
        if rule_type == "text":
            continue
        raw_id = str(getattr(rule, "id", "") or "").strip() or None
        if allowed_ids and (raw_id is None or raw_id not in allowed_ids):
            continue
        metric = str(getattr(rule, "metric", None) or getattr(rule, "rule", None) or "").strip() or None
        rule_loc = f"{base_location}[{raw_id or idx}]"
        out.append(
            DeclaredQualityRule(
                schema_name=schema_name,
                field_name=field_name,
                location=rule_loc,
                quality_id=raw_id,
                rule_type=rule_type,
                metric=metric,
            )
        )


def _resolve_rule_type(rule: DataQuality) -> str:
    explicit = str(getattr(rule, "type", "") or "").strip().casefold()
    if explicit:
        return explicit
    return "library"


def _normalize_result_token(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "value") and isinstance(value.value, str):
        token = value.value.strip().casefold()
    elif hasattr(value, "name") and isinstance(value.name, str):
        token = value.name.strip().casefold()
    elif isinstance(value, str):
        token = value.strip().casefold()
    else:
        return None
    return token if token in _VALID_CHECK_RESULTS else None


def _is_quality_check(check: Any) -> bool:
    category = str(getattr(check, "category", "") or "").strip().casefold()
    check_type = str(getattr(check, "type", "") or "").strip().casefold()
    quality_id = str(getattr(check, "qualityId", "") or "").strip()
    if category == "quality" or check_type == "quality" or bool(quality_id):
        return True
    return False


def _format_check_location(check: Any, fallback_idx: int) -> str:
    model = str(getattr(check, "model", "") or "").strip()
    field_name = str(getattr(check, "field", "") or "").strip()
    quality_id = str(getattr(check, "qualityId", "") or "").strip()
    if model and field_name:
        base = f"schema[{model}].properties[{field_name}]"
    elif model:
        base = f"schema[{model}]"
    else:
        base = "contract"
    if quality_id:
        return f"{base}.quality[{quality_id}]"
    return f"{base}.quality[{fallback_idx}]"


def _clean_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _resolve_declared_rules_or_fail(
    contract: OpenDataContractStandard,
    *,
    cfg: DataContractDQConfig,
    requested_quality_ids: list[str],
    compat_version: str | None,
) -> tuple[DeclaredQualityRule, ...] | RawCheckOutcome:
    """Extract executable ODCS quality rules and fail closed on missing IDs or empty scope."""
    declared_rules = extract_declared_executable_quality_rules(
        contract,
        schema_name=cfg.schema_name,
        quality_ids=requested_quality_ids,
    )
    if requested_quality_ids:
        found_ids = {
            rule.quality_id
            for rule in declared_rules
            if rule.quality_id is not None
        }
        missing_requested = sorted(set(requested_quality_ids) - found_ids)
        if missing_requested:
            return RawCheckOutcome(
                outcome=CheckOutcome.INDETERMINATE,
                failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
                summary=(
                    "Requested quality_id(s) were not found among declared executable ODCS "
                    f"quality rules: {', '.join(missing_requested)}."
                ),
                pointers=tuple(
                    FeedbackPointer(
                        location="contract.quality",
                        rule_id=missing_id,
                        hint="Requested quality_id does not exist as an executable quality rule in scope.",
                    )
                    for missing_id in missing_requested
                ),
                reason_codes=("REQUESTED_QUALITY_ID_NOT_FOUND",),
                evidence={
                    "datacontract_cli_version": compat_version,
                    "requested_quality_ids": requested_quality_ids,
                    "missing_quality_ids": missing_requested,
                    "schema_name": cfg.schema_name,
                    "data_slice": cfg.data_slice,
                },
            )
    if not declared_rules:
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            summary=(
                "Contract declares zero executable ODCS quality rules for the selected scope; "
                "refusing to emit a vacuous PASS."
            ),
            reason_codes=("NO_DECLARED_EXECUTABLE_QUALITY_RULES",),
            evidence={
                "datacontract_cli_version": compat_version,
                "declared_rule_count": 0,
                "executed_check_count": 0,
                "schema_name": cfg.schema_name,
                "data_slice": cfg.data_slice,
            },
        )
    return declared_rules


def _build_init_kwargs(
    contract: OpenDataContractStandard,
    cfg: DataContractDQConfig,
    *,
    filters_dict: dict[str, str] | None,
    requested_quality_ids: list[str],
) -> dict[str, Any]:
    """Construct DataContract.__init__ kwargs enforcing non-negotiable SemaPact invariants."""
    init_kwargs: dict[str, Any] = dict(cfg.extra_init_kwargs)
    # Caller extra_init_kwargs must never weaken quality-only or sample-free execution.
    init_kwargs["data_contract"] = contract.model_copy(deep=True)
    init_kwargs["check_categories"] = {"quality"}
    init_kwargs["include_failed_samples"] = False
    if cfg.server is not None:
        init_kwargs["server"] = cfg.server
    if cfg.schema_name:
        init_kwargs["schema_name"] = cfg.schema_name
    if filters_dict is not None:
        init_kwargs["filters"] = filters_dict
    if cfg.filter_expr is not None:
        init_kwargs["filter"] = cfg.filter_expr
    if requested_quality_ids:
        init_kwargs["quality_ids"] = set(requested_quality_ids)
    return init_kwargs


def _validate_run_contract_shape(
    run: Any,
    *,
    compat_version: str | None,
    redacted_stdout: str,
    redacted_stderr: str,
) -> tuple[str, list[tuple[int, Any, str]], list[FeedbackPointer]] | RawCheckOutcome:
    """Validate upstream Run shape strictly and partition executed checks."""
    if run is None or not hasattr(run, "result") or not hasattr(run, "checks"):
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            summary="Delegated datacontract-cli returned malformed Run output (missing result or checks).",
            reason_codes=("DATACONTRACT_CLI_MALFORMED_OUTPUT",),
            evidence={
                "datacontract_cli_version": compat_version,
                "output_type": type(run).__name__,
                "captured_stdout": redacted_stdout,
                "captured_stderr": redacted_stderr,
            },
        )

    run_result = _normalize_result_token(getattr(run, "result", None))
    raw_checks = getattr(run, "checks", None)
    if run_result is None or not isinstance(raw_checks, list):
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            summary="Delegated datacontract-cli returned invalid Run.result or non-list Run.checks.",
            reason_codes=("DATACONTRACT_CLI_MALFORMED_OUTPUT",),
            evidence={
                "datacontract_cli_version": compat_version,
                "raw_run_result": redact_text(str(getattr(run, "result", None))),
                "checks_type": type(raw_checks).__name__,
                "captured_stdout": redacted_stdout,
                "captured_stderr": redacted_stderr,
            },
        )

    quality_checks: list[tuple[int, Any, str]] = []
    general_errors: list[FeedbackPointer] = []
    for idx, check in enumerate(raw_checks):
        if check is None or not hasattr(check, "result"):
            return RawCheckOutcome(
                outcome=CheckOutcome.INDETERMINATE,
                failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
                summary=f"Malformed check entry at index {idx} in datacontract-cli Run.checks.",
                reason_codes=("DATACONTRACT_CLI_MALFORMED_OUTPUT",),
                evidence={
                    "datacontract_cli_version": compat_version,
                    "invalid_check_index": idx,
                    "captured_stdout": redacted_stdout,
                    "captured_stderr": redacted_stderr,
                },
            )
        check_res = _normalize_result_token(getattr(check, "result", None))
        if check_res is None:
            return RawCheckOutcome(
                outcome=CheckOutcome.INDETERMINATE,
                failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
                summary=f"Unsupported check result value at index {idx} in datacontract-cli output.",
                reason_codes=("DATACONTRACT_CLI_MALFORMED_OUTPUT",),
                evidence={
                    "datacontract_cli_version": compat_version,
                    "invalid_check_index": idx,
                    "captured_stdout": redacted_stdout,
                    "captured_stderr": redacted_stderr,
                },
            )
        if _is_quality_check(check):
            quality_checks.append((idx, check, check_res))
        elif check_res in {"error", "failed"}:
            reason_msg = redact_text(
                str(
                    getattr(check, "reason", None)
                    or getattr(check, "name", None)
                    or "Execution error"
                ),
                max_chars=160,
            )
            general_errors.append(
                FeedbackPointer(
                    location=_format_check_location(check, idx),
                    rule_id=(
                        str(
                            getattr(check, "qualityId", "")
                            or getattr(check, "type", "")
                            or ""
                        ).strip()
                        or None
                    ),
                    hint=reason_msg or "Runner error",
                )
            )

    return run_result, quality_checks, general_errors


def _verify_run_identity(
    run: Any,
    *,
    contract: OpenDataContractStandard,
    cfg: DataContractDQConfig,
    failure_evidence: dict[str, Any],
) -> RawCheckOutcome | None:
    """Fail closed when non-empty upstream Run identity metadata disagrees with requested contract/server."""
    run_contract_id = _clean_optional_str(getattr(run, "dataContractId", None))
    run_contract_version = _clean_optional_str(getattr(run, "dataContractVersion", None))
    run_server = _clean_optional_str(getattr(run, "server", None))

    expected_contract_id = _clean_optional_str(contract.id)
    expected_contract_version = _clean_optional_str(contract.version)
    expected_server = _clean_optional_str(cfg.server)

    mismatch_pointers: list[FeedbackPointer] = []
    if run_contract_id is not None and run_contract_id != expected_contract_id:
        mismatch_pointers.append(
            FeedbackPointer(
                location="run.dataContractId",
                rule_id="DATACONTRACT_RUN_IDENTITY_MISMATCH",
                hint=(
                    f"Upstream Run dataContractId '{run_contract_id}' does not match "
                    f"contract.id '{expected_contract_id or ''}'."
                ),
            )
        )
    if (
        run_contract_version is not None
        and run_contract_version != expected_contract_version
    ):
        mismatch_pointers.append(
            FeedbackPointer(
                location="run.dataContractVersion",
                rule_id="DATACONTRACT_RUN_IDENTITY_MISMATCH",
                hint=(
                    f"Upstream Run dataContractVersion '{run_contract_version}' does not match "
                    f"contract.version '{expected_contract_version or ''}'."
                ),
            )
        )
    if (
        run_server is not None
        and expected_server is not None
        and run_server != expected_server
    ):
        mismatch_pointers.append(
            FeedbackPointer(
                location="run.server",
                rule_id="DATACONTRACT_RUN_IDENTITY_MISMATCH",
                hint=(
                    f"Upstream Run server '{run_server}' does not match "
                    f"configured server '{expected_server}'."
                ),
            )
        )

    if not mismatch_pointers:
        return None
    return RawCheckOutcome(
        outcome=CheckOutcome.BLOCK,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        summary=(
            "Delegated datacontract-cli Run identity metadata does not match "
            "the requested contract/server."
        ),
        pointers=tuple(mismatch_pointers),
        reason_codes=("DATACONTRACT_RUN_IDENTITY_MISMATCH",),
        evidence=failure_evidence,
    )


def _verify_declared_vs_executed_alignment(
    declared_rules: tuple[DeclaredQualityRule, ...],
    quality_checks: list[tuple[int, Any, str]],
    executed_ids: set[str],
    *,
    failure_evidence: dict[str, Any],
) -> RawCheckOutcome | None:
    """Fail closed when any declared executable quality rule was silently skipped."""
    missing_id_pointers: list[FeedbackPointer] = []
    for rule in declared_rules:
        if rule.quality_id is not None and rule.quality_id not in executed_ids:
            missing_id_pointers.append(
                FeedbackPointer(
                    location=rule.location,
                    rule_id=rule.quality_id,
                    hint="Declared executable quality rule was not executed by datacontract-cli.",
                )
            )

    if len(quality_checks) >= len(declared_rules) and not missing_id_pointers:
        return None

    if not missing_id_pointers:
        missing_id_pointers.append(
            FeedbackPointer(
                location="contract.quality",
                rule_id=None,
                hint=(
                    f"Declared {len(declared_rules)} executable quality rule(s) "
                    f"but datacontract-cli executed only {len(quality_checks)}."
                ),
            )
        )
    return RawCheckOutcome(
        outcome=CheckOutcome.INDETERMINATE,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        summary=(
            f"Declared vs executed DQ rule mismatch: declared {len(declared_rules)} "
            f"executable rule(s), executed {len(quality_checks)}."
        ),
        pointers=tuple(missing_id_pointers),
        reason_codes=("DQ_DECLARED_EXECUTED_MISMATCH",),
        evidence=failure_evidence,
    )


def _classify_quality_checks(
    quality_checks: list[tuple[int, Any, str]],
    *,
    run_result: str,
    compat_version: str | None,
    base_evidence: dict[str, Any],
    failure_evidence: dict[str, Any],
) -> RawCheckOutcome:
    """Classify executed quality check statuses (fail closed on error/unknown/info)."""
    failed_pointers: list[FeedbackPointer] = []
    indeterminate_pointers: list[FeedbackPointer] = []
    has_error_check = False
    warning_pointers: list[FeedbackPointer] = []

    for idx, check, check_res in quality_checks:
        if check_res == "passed":
            continue
        default_msg = (
            "Quality check warning"
            if check_res == "warning"
            else (
                "Quality rule failed"
                if check_res == "failed"
                else f"Quality check returned non-passing result '{check_res}'"
            )
        )
        reason_msg = redact_text(
            str(
                getattr(check, "reason", None)
                or getattr(check, "name", None)
                or default_msg
            ),
            max_chars=160,
        )
        ptr = FeedbackPointer(
            location=_format_check_location(check, idx),
            rule_id=(
                str(
                    getattr(check, "qualityId", "")
                    or getattr(check, "name", "")
                    or ""
                ).strip()
                or None
            ),
            hint=reason_msg or default_msg,
        )
        if check_res == "warning":
            warning_pointers.append(ptr)
        elif check_res == "failed":
            failed_pointers.append(ptr)
        else:
            if check_res == "error":
                has_error_check = True
            indeterminate_pointers.append(ptr)

    base_evidence["warning_count"] = len(warning_pointers)
    failure_evidence["warning_count"] = len(warning_pointers)

    if indeterminate_pointers:
        reason_code = (
            "DATACONTRACT_CLI_EXECUTION_ERROR"
            if has_error_check
            else "DATACONTRACT_CLI_INDETERMINATE_CHECK"
        )
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            summary=(
                f"Delegated DQ check returned indeterminate/error status on "
                f"{len(indeterminate_pointers)} rule(s)."
            ),
            pointers=tuple(indeterminate_pointers + failed_pointers),
            reason_codes=(reason_code,),
            evidence=failure_evidence,
        )

    if failed_pointers or run_result == "failed":
        return RawCheckOutcome(
            outcome=CheckOutcome.FAIL,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            summary=f"Delegated DQ check failed on {len(failed_pointers)} of {len(quality_checks)} rule(s).",
            pointers=tuple(failed_pointers),
            reason_codes=("DATA_QUALITY_CHECK_FAILED",),
            evidence=failure_evidence,
        )

    if run_result not in {"passed", "warning"}:
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            summary=f"Delegated DQ check completed with non-passing run result '{run_result}'.",
            reason_codes=("DATACONTRACT_CLI_NON_PASSING_RESULT",),
            evidence=failure_evidence,
        )

    warning_suffix = (
        f" with {len(warning_pointers)} warning(s)"
        if warning_pointers or run_result == "warning"
        else ""
    )
    return RawCheckOutcome(
        outcome=CheckOutcome.PASS,
        failure_class=CheckFailureClass.NONE,
        summary=(
            f"All {len(quality_checks)} declared executable DQ rule(s) passed{warning_suffix} "
            f"via datacontract-cli {compat_version}."
        ),
        pointers=tuple(warning_pointers),
        evidence=base_evidence,
    )


def execute_datacontract_dq_check(
    contract: OpenDataContractStandard,
    *,
    config: DataContractDQConfig | None = None,
    version_getter: Callable[[], str] | None = None,
    datacontract_cls: type[Any] | None = None,
) -> RawCheckOutcome:
    """Execute delegated quality checks via datacontract-cli>=1.2.0 with fail-closed alignment."""
    cfg = config or DataContractDQConfig()
    filters_dict = dict(cfg.filters) if cfg.filters else None
    requested_quality_ids = sorted(
        {qid.strip() for qid in cfg.quality_ids if qid and qid.strip()}
    )

    compat = verify_datacontract_cli_compatibility(
        version_getter=version_getter,
        datacontract_cls=datacontract_cls,
        require_filters=filters_dict is not None,
        require_filter_expr=bool(cfg.filter_expr),
        require_quality_ids=bool(requested_quality_ids),
    )
    if not compat.compatible:
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.ENVIRONMENT_PRECONDITION,
            summary=compat.reason or "Incompatible datacontract-cli environment.",
            reason_codes=(compat.reason_code or "DATACONTRACT_CLI_VERSION_UNSUPPORTED",),
            evidence={
                "datacontract_cli_version": compat.version,
                "min_supported_version": ".".join(str(x) for x in MIN_DATACONTRACT_CLI_VERSION),
            },
        )

    declared_or_fail = _resolve_declared_rules_or_fail(
        contract,
        cfg=cfg,
        requested_quality_ids=requested_quality_ids,
        compat_version=compat.version,
    )
    if isinstance(declared_or_fail, RawCheckOutcome):
        return declared_or_fail
    declared_rules = declared_or_fail

    dc_cls = datacontract_cls or _default_datacontract_cls()
    init_kwargs = _build_init_kwargs(
        contract,
        cfg,
        filters_dict=filters_dict,
        requested_quality_ids=requested_quality_ids,
    )

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            runner = dc_cls(**init_kwargs)
            run = runner.test()
    except Exception as exc:
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.EXECUTION_ERROR,
            summary=f"Delegated datacontract-cli execution raised {type(exc).__name__}: {redact_text(str(exc))}",
            reason_codes=("DATACONTRACT_CLI_EXECUTION_ERROR",),
            evidence={
                "datacontract_cli_version": compat.version,
                "error_type": type(exc).__name__,
                "error_message": redact_text(str(exc)),
                "captured_stdout": redact_text(stdout_buf.getvalue(), max_chars=512),
                "captured_stderr": redact_text(stderr_buf.getvalue(), max_chars=512),
                "data_slice": cfg.data_slice,
            },
        )

    raw_stdout = stdout_buf.getvalue()
    raw_stderr = stderr_buf.getvalue()
    redacted_stdout = redact_text(raw_stdout, max_chars=512)
    redacted_stderr = redact_text(raw_stderr, max_chars=512)

    parsed_or_fail = _validate_run_contract_shape(
        run,
        compat_version=compat.version,
        redacted_stdout=redacted_stdout,
        redacted_stderr=redacted_stderr,
    )
    if isinstance(parsed_or_fail, RawCheckOutcome):
        return parsed_or_fail
    run_result, quality_checks, general_errors = parsed_or_fail

    executed_quality_ids = sorted(
        {
            str(getattr(chk, "qualityId", "") or "").strip()
            for _, chk, _ in quality_checks
            if str(getattr(chk, "qualityId", "") or "").strip()
        }
    )
    base_evidence: dict[str, Any] = {
        "datacontract_cli_version": compat.version,
        "datacontract_run_id": getattr(run, "runId", None),
        "run_contract_id": _clean_optional_str(getattr(run, "dataContractId", None)),
        "run_contract_version": _clean_optional_str(getattr(run, "dataContractVersion", None)),
        "run_server": _clean_optional_str(getattr(run, "server", None)),
        "server": cfg.server,
        "schema_name": cfg.schema_name,
        "filters": filters_dict,
        "filter_expr": cfg.filter_expr,
        "data_slice": cfg.data_slice,
        "declared_rule_count": len(declared_rules),
        "declared_quality_ids": sorted(
            {rule.quality_id for rule in declared_rules if rule.quality_id is not None}
        ),
        "executed_check_count": len(quality_checks),
        "executed_quality_ids": executed_quality_ids,
        "run_result": run_result,
        "include_failed_samples": False,
        "captured_stdout_chars": len(raw_stdout),
        "captured_stderr_chars": len(raw_stderr),
    }
    failure_evidence: dict[str, Any] = {
        **base_evidence,
        "captured_stdout": redacted_stdout,
        "captured_stderr": redacted_stderr,
    }

    identity_failure = _verify_run_identity(
        run,
        contract=contract,
        cfg=cfg,
        failure_evidence=failure_evidence,
    )
    if identity_failure is not None:
        return identity_failure

    if general_errors:
        return RawCheckOutcome(
            outcome=CheckOutcome.INDETERMINATE,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            summary=f"Delegated datacontract-cli encountered {len(general_errors)} execution error(s).",
            pointers=tuple(general_errors),
            reason_codes=("DATACONTRACT_CLI_EXECUTION_ERROR",),
            evidence=failure_evidence,
        )

    alignment_failure = _verify_declared_vs_executed_alignment(
        declared_rules,
        quality_checks,
        set(executed_quality_ids),
        failure_evidence=failure_evidence,
    )
    if alignment_failure is not None:
        return alignment_failure

    return _classify_quality_checks(
        quality_checks,
        run_result=run_result,
        compat_version=compat.version,
        base_evidence=base_evidence,
        failure_evidence=failure_evidence,
    )
