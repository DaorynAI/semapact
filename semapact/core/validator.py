from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from open_data_contract_standard.model import (
    DataQuality,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
)

from semapact.utils.schema_utils import contract_to_model

_VALID_ISSUE_SEVERITIES: frozenset[str] = frozenset({"error", "warning"})


@dataclass(slots=True)
class ValidationIssue:
    """Represents a contract validation issue with canonical severity."""

    path: str
    message: str
    severity: str = "error"

    def __post_init__(self) -> None:
        normalized = str(self.severity).strip().lower()
        if normalized not in _VALID_ISSUE_SEVERITIES:
            raise ValueError(
                f"Invalid ValidationIssue severity {self.severity!r}; expected one of: error, warning"
            )
        self.severity = normalized

    @property
    def is_warning(self) -> bool:
        return self.severity == "warning"

    @property
    def is_error(self) -> bool:
        return self.severity == "error"


def coerce_plugin_validation_issues(
    hook_name: str,
    items: Iterable[Any],
) -> list[ValidationIssue]:
    """Validate that every item returned by a validation plugin hook is a ValidationIssue."""
    from semapact.exceptions import ValidationError as SemaPactValidationError

    validated: list[ValidationIssue] = []
    for item in items:
        if not isinstance(item, ValidationIssue):
            raise SemaPactValidationError(
                f"Plugin hook '{hook_name}' returned invalid item of type "
                f"{type(item).__name__}; expected ValidationIssue"
            )
        validated.append(item)
    return validated


@dataclass(slots=True)
class ValidationReport:
    """Validation result envelope."""

    valid: bool
    issues: list[ValidationIssue] = field(default_factory=list)


@dataclass(slots=True)
class ContractValidator:
    """Validate ODCS schema structure and quality rule completeness."""

    def validate(
        self,
        contract_input: OpenDataContractStandard | dict[str, Any] | str | Path,
        *,
        path: str | Path | None = None,
    ) -> ValidationReport:
        from datacontract.data_contract import DataContract
        from pydantic import ValidationError

        from semapact.core.plugin_registry import PluginRegistry
        from semapact.exceptions import ValidationError as SemaPactValidationError

        issues: list[ValidationIssue] = []

        # 1. Strict ODCS Pydantic validation
        contract = None
        try:
            contract = _normalize_contract(contract_input)
        except ValidationError as e:
            for error in e.errors():
                loc = ".".join(str(p) for p in error["loc"])
                issues.append(
                    ValidationIssue(path=loc, message=error["msg"], severity="error")
                )
        except Exception as e:
            raise SemaPactValidationError(f"Failed to normalize contract: {e}") from e

        if not contract:
            return ValidationReport(valid=False, issues=issues)

        # 2. Base datacontract-cli linting (fastjsonschema)
        # We can pass the validated model directly to DataContract.
        # This bypasses serialization issues where fastjsonschema fails on intermediate dict representations.
        cli_dc = DataContract(data_contract=contract)
        run_result = cli_dc.lint()

        if run_result and run_result.checks:
            for check in run_result.checks:
                # check.result is an enum DataContract ResultEnum, but mypy might not know
                if check.result and getattr(check.result, "name", str(check.result)) != "passed":
                    issues.append(
                        ValidationIssue(
                            path="datacontract-cli",
                            message=str(check.reason or getattr(check, "name", "Validation failed") or "Validation failed"),
                            severity="error",
                        )

                    )

        # 3. Advanced semantic checks and lifecycle validation
        issues.extend(self._validate_contract_lifecycle(contract))
        if contract.schema_:
            for schema_idx, schema_obj in enumerate(contract.schema_):
                issues.extend(self._validate_schema_object(schema_idx, schema_obj))

        # 4. Read-only organization plugin rules (each plugin receives its own deep copy)
        resolved_path = (
            str(path)
            if path is not None
            else (str(contract_input) if isinstance(contract_input, (str, Path)) else None)
        )
        plugin_results = PluginRegistry.collect_hook(
            "on_validate_contract",
            contract,
            path=resolved_path,
            isolate_args=True,
        )
        issues.extend(coerce_plugin_validation_issues("on_validate_contract", plugin_results))

        return ValidationReport(
            valid=not any(issue.is_error for issue in issues),
            issues=issues,
        )

    def _validate_contract_lifecycle(
        self, contract: OpenDataContractStandard
    ) -> list[ValidationIssue]:
        from semapact.lifecycle.status import normalize_status

        issues: list[ValidationIssue] = []
        if contract.status is not None and str(contract.status).strip() != "":
            try:
                normalize_status(contract.status)
            except ValueError as exc:
                issues.append(
                    ValidationIssue(
                        path="status",
                        message=f"Invalid contract lifecycle status: {exc}",
                        severity="error",
                    )
                )

        if contract.customProperties:
            for item in contract.customProperties:
                if str(getattr(item, "property", "") or "").strip().lower() == "lifecyclestatus":
                    val = getattr(item, "value", None)
                    if val is not None and str(val).strip() != "":
                        try:
                            normalize_status(val)
                        except ValueError as exc:
                            issues.append(
                                ValidationIssue(
                                    path="customProperties.lifecycleStatus",
                                    message=f"Invalid contract customProperties lifecycleStatus: {exc}",
                                    severity="error",
                                )
                            )
        return issues

    def _validate_schema_object(
        self, schema_idx: int, schema_obj: SchemaObject
    ) -> list[ValidationIssue]:
        from semapact.lifecycle.status import normalize_status

        issues: list[ValidationIssue] = []
        path = f"schema[{schema_idx}]"

        if schema_obj.customProperties:
            for item in schema_obj.customProperties:
                if str(getattr(item, "property", "") or "").strip().lower() == "lifecyclestatus":
                    val = getattr(item, "value", None)
                    if val is not None and str(val).strip() != "":
                        try:
                            normalize_status(val)
                        except ValueError as exc:
                            issues.append(
                                ValidationIssue(
                                    path=f"{path}.customProperties.lifecycleStatus",
                                    message=f"Invalid schema customProperties lifecycleStatus: {exc}",
                                    severity="error",
                                )
                            )

        if schema_obj.properties:
            for prop_idx, prop in enumerate(schema_obj.properties):
                issues.extend(
                    self._validate_property(f"{path}.properties[{prop_idx}]", prop)
                )

        if schema_obj.quality:
            issues.extend(
                self._validate_quality_rules(f"{path}.quality", schema_obj.quality)
            )

        return issues

    def _validate_property(
        self, path: str, prop: SchemaProperty
    ) -> list[ValidationIssue]:
        from semapact.lifecycle.status import normalize_status

        issues: list[ValidationIssue] = []

        if prop.customProperties:
            for item in prop.customProperties:
                if str(getattr(item, "property", "") or "").strip().lower() == "lifecyclestatus":
                    val = getattr(item, "value", None)
                    if val is not None and str(val).strip() != "":
                        try:
                            normalize_status(val)
                        except ValueError as exc:
                            issues.append(
                                ValidationIssue(
                                    path=f"{path}.customProperties.lifecycleStatus",
                                    message=f"Invalid property customProperties lifecycleStatus: {exc}",
                                    severity="error",
                                )
                            )

        if prop.quality:
            issues.extend(self._validate_quality_rules(f"{path}.quality", prop.quality))

        if prop.properties:
            for idx, nested_prop in enumerate(prop.properties):
                issues.extend(
                    self._validate_property(f"{path}.properties[{idx}]", nested_prop)
                )

        if prop.items:
            issues.extend(self._validate_property(f"{path}.items", prop.items))

        return issues


    def _validate_quality_rules(
        self, path: str, rules: Iterable[DataQuality | None]
    ) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []

        for idx, rule in enumerate(rules):
            if rule is None:
                issues.append(
                    ValidationIssue(
                        path=f"{path}[{idx}]", message="Quality rule must not be null"
                    )
                )
                continue

            issues.extend(self._validate_quality_rule(f"{path}[{idx}]", rule))

        return issues

    def _validate_quality_rule(
        self, path: str, rule: DataQuality
    ) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []
        rule_type = self._quality_rule_type(rule)

        if rule_type not in {"library", "text", "sql", "custom"}:
            issues.append(
                ValidationIssue(
                    path=f"{path}.type",
                    message="Quality rule type must be one of: library, text, sql, custom",
                )
            )
            return issues

        if rule_type == "library":
            metric = str(rule.metric or rule.rule or "").strip()
            if not metric:
                issues.append(
                    ValidationIssue(
                        path=f"{path}.metric",
                        message="Library quality rule metric is required",
                    )
                )
                return issues

            if metric not in {
                "nullValues",
                "missingValues",
                "invalidValues",
                "duplicateValues",
                "rowCount",
            }:
                issues.append(
                    ValidationIssue(
                        path=f"{path}.metric",
                        message="Unsupported ODCS library metric",
                    )
                )

            if not self._has_comparison(rule):
                issues.append(
                    ValidationIssue(
                        path=path,
                        message="Library quality rule must include at least one comparison operator",
                    )
                )

            arguments = rule.arguments
            if metric == "missingValues" and not self._argument_value(
                arguments, "missingValues"
            ):
                issues.append(
                    ValidationIssue(
                        path=f"{path}.arguments.missingValues",
                        message="missingValues metric requires arguments.missingValues",
                    )
                )
            if metric == "invalidValues" and not (
                self._argument_value(arguments, "validValues")
                or self._argument_value(arguments, "pattern")
            ):
                issues.append(
                    ValidationIssue(
                        path=f"{path}.arguments",
                        message="invalidValues metric requires arguments.validValues or arguments.pattern",
                    )
                )
            if (
                metric == "duplicateValues"
                and path.startswith("schema[")
                and ".properties[" not in path
            ):
                if not self._argument_value(arguments, "properties"):
                    issues.append(
                        ValidationIssue(
                            path=f"{path}.arguments.properties",
                            message="Schema-level duplicateValues metric requires arguments.properties",
                        )
                    )

        elif rule_type == "text":
            if not str(rule.description or "").strip():
                issues.append(
                    ValidationIssue(
                        path=f"{path}.description",
                        message="Text quality rule description is required",
                    )
                )

        elif rule_type == "sql":
            if not str(rule.query or "").strip():
                issues.append(
                    ValidationIssue(
                        path=f"{path}.query",
                        message="SQL quality rule query is required",
                    )
                )
            if not self._has_comparison(rule):
                issues.append(
                    ValidationIssue(
                        path=path,
                        message="SQL quality rule must include at least one comparison operator",
                    )
                )

        elif rule_type == "custom":
            if not str(rule.engine or "").strip():
                issues.append(
                    ValidationIssue(
                        path=f"{path}.engine",
                        message="Custom quality rule engine is required",
                    )
                )
            if not str(rule.implementation or "").strip():
                issues.append(
                    ValidationIssue(
                        path=f"{path}.implementation",
                        message="Custom quality rule implementation is required",
                    )
                )

        return issues

    def _quality_rule_type(self, rule: DataQuality) -> str:
        explicit_type = str(rule.type or "").strip()
        if explicit_type:
            return explicit_type
        if rule.metric or rule.rule:
            return "library"
        return "library"

    def _has_comparison(self, rule: DataQuality) -> bool:
        return any(
            value is not None
            for value in (
                rule.mustBe,
                rule.mustNotBe,
                rule.mustBeGreaterThan,
                rule.mustBeGreaterOrEqualTo,
                rule.mustBeLessThan,
                rule.mustBeLessOrEqualTo,
                rule.mustBeBetween,
                rule.mustNotBeBetween,
            )
        )

    def _argument_value(self, arguments: dict[str, Any] | None, key: str) -> Any:
        if arguments is None:
            return None
        return arguments.get(key)


def validate(
    contract_input: OpenDataContractStandard | dict[str, Any] | str | Path,
) -> ValidationReport:
    """Validate a contract input using the shared ContractValidator."""
    return ContractValidator().validate(contract_input)


def _normalize_contract(
    contract_input: OpenDataContractStandard | dict[str, Any] | str | Path,
) -> OpenDataContractStandard:
    """Normalize supported validator inputs into the canonical ODCS model."""
    if isinstance(contract_input, dict):
        return OpenDataContractStandard.model_validate(contract_input)
    return contract_to_model(contract_input)
