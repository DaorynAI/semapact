from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import Any, Sequence

from open_data_contract_standard.model import OpenDataContractStandard

from semapact.governance_codes import GovernanceReasonCode
from semapact.lifecycle.changes import (
    GovernanceChange,
    GovernanceChangeType,
    GovernanceEntityType,
    analyze_governance_changes,
)
from semapact.lifecycle.helpers import (
    decimal_precision_reduction,
    decimal_scale_reduction,
)
from semapact.lifecycle.identity import (
    build_property_index,
    build_schema_index,
    validate_contract_identities,
)
from semapact.lifecycle.status import (
    LifecycleStatus,
    is_active_contract,
    participates_in_breaking_checks,
    resolve_property_lifecycle,
    resolve_schema_lifecycle,
)

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class BreakingChange:
    """Detected breaking change in lifecycle evaluation."""

    code: GovernanceReasonCode
    path: str
    message: str


@dataclass(slots=True)
class PolicyEvaluation:
    """Lifecycle policy evaluation result."""

    valid: bool
    breaking_changes: list[BreakingChange] = field(default_factory=list)
    id_violation: bool = False
    version_violation: bool = False
    evidence_violation: bool = False
    non_weakening_violation: bool = False
    annotated_changes: tuple[GovernanceChange, ...] = ()


def evaluate_merge_policy(
    base_contract: OpenDataContractStandard,
    merged_contract: OpenDataContractStandard,
    *,
    changes: Sequence[GovernanceChange] | None = None,
    upstream_enum_evidence: Mapping[str, AbstractSet[str]] | None = None,
) -> PolicyEvaluation:
    """Validate identities for all contracts and evaluate breaking & non-weakening rules for active contracts."""
    validate_contract_identities(base_contract)
    validate_contract_identities(merged_contract)

    canonical_changes = (
        analyze_governance_changes(base_contract, merged_contract)
        if changes is None
        else tuple(changes)
    )

    breaks: list[BreakingChange] = []
    id_violation = False
    version_violation = False
    evidence_violation = False
    non_weakening_violation = False
    annotated_changes: list[GovernanceChange] = []

    normalized_evidence: dict[str, set[str]] | None = (
        {k.strip().lower(): {str(v) for v in vals} for k, vals in upstream_enum_evidence.items()}
        if upstream_enum_evidence is not None
        else None
    )

    base_is_active = is_active_contract(base_contract)
    base_schema_index = build_schema_index(base_contract) if base_is_active else {}
    cand_schema_index = build_schema_index(merged_contract) if base_is_active else {}

    for change in canonical_changes:
        change_breaks: list[BreakingChange] = []
        change_reasons: list[GovernanceReasonCode] = list(change.reason_codes)

        # 1. Contract root violations
        if change.entity_type == GovernanceEntityType.CONTRACT:
            if change.field == "id":
                id_violation = True
                LOGGER.warning(
                    "Policy violation: Root ID changed in contract %s", base_contract.id
                )
                brk = BreakingChange(
                    code=GovernanceReasonCode.CONTRACT_ID_CHANGED,
                    path="id",
                    message="Contract ID mismatch. You changed the root ID of the contract, which is immutable. If you want to create a new contract, use 'semapact import --new' or change the ID back.",
                )
                change_breaks.append(brk)
                change_reasons.append(brk.code)
            elif change.field == "version":
                version_violation = True
                LOGGER.warning(
                    "Policy violation: Root version changed in contract %s", base_contract.id
                )
                brk = BreakingChange(
                    code=GovernanceReasonCode.CONTRACT_VERSION_MANUALLY_CHANGED,
                    path="version",
                    message="Contract version mismatch. Contract versions are release-managed and cannot be manually updated during normal import/merge. Please revert the version change; SemaPact sets the release version during 'semapact release finalize'.",
                )
                change_breaks.append(brk)
                change_reasons.append(brk.code)

        # 2. Active contract breaking change evaluation
        if base_is_active:
            if change.entity_type == GovernanceEntityType.SCHEMA:
                schema_id = change.identity[0]
                base_schema = base_schema_index.get(schema_id)
                if base_schema is not None:
                    schema_status = resolve_schema_lifecycle(base_schema, contract=base_contract)
                    if (
                        participates_in_breaking_checks(schema_status)
                        and change.change_type == GovernanceChangeType.REMOVE
                        and change.field is None
                    ):
                        brk = BreakingChange(
                            code=GovernanceReasonCode.SCHEMA_REMOVED,
                            path=change.path,
                            message="Schema removed from active contract",
                        )
                        change_breaks.append(brk)
                        change_reasons.append(brk.code)

            elif change.entity_type == GovernanceEntityType.RELATIONSHIP:
                schema_id = change.identity[0]
                base_schema = base_schema_index.get(schema_id)
                if base_schema is not None:
                    schema_status = resolve_schema_lifecycle(base_schema, contract=base_contract)
                    if participates_in_breaking_checks(schema_status) and change.change_type == GovernanceChangeType.REMOVE:
                        rel_hash = change.identity[-1]
                        brk = BreakingChange(
                            code=GovernanceReasonCode.RELATIONSHIP_REMOVED,
                            path=change.path,
                            message=f"Relationship '{rel_hash}' removed from active lifecycle scope. Downstream joins may fail.",
                        )
                        change_breaks.append(brk)
                        change_reasons.append(brk.code)

            elif change.entity_type == GovernanceEntityType.PROPERTY:
                schema_id = change.identity[0]
                prop_name = change.identity[1]
                base_schema = base_schema_index.get(schema_id)
                if base_schema is not None:
                    schema_status = resolve_schema_lifecycle(base_schema, contract=base_contract)
                    if participates_in_breaking_checks(schema_status):
                        base_props = build_property_index(schema_id, base_schema.properties or [])
                        base_prop = base_props.get((schema_id, prop_name))
                        if base_prop is not None:
                            prop_status = resolve_property_lifecycle(base_prop, parent_lifecycle=schema_status)
                            if participates_in_breaking_checks(prop_status):
                                if change.change_type == GovernanceChangeType.REMOVE and change.field is None:
                                    brk = BreakingChange(
                                        code=GovernanceReasonCode.PROPERTY_REMOVED,
                                        path=change.path,
                                        message="Property removed from active lifecycle scope",
                                    )
                                    change_breaks.append(brk)
                                    change_reasons.append(brk.code)
                                elif change.change_type == GovernanceChangeType.MODIFY:
                                    if change.field == "logicalType":
                                        b_log = change.before
                                        c_log = change.after
                                        if b_log is not None and c_log is not None and str(b_log) != str(c_log):
                                            brk = BreakingChange(
                                                code=GovernanceReasonCode.LOGICAL_TYPE_CHANGED,
                                                path=change.path,
                                                message=f"Logical type changed from {b_log!r} to {c_log!r}",
                                            )
                                            change_breaks.append(brk)
                                            change_reasons.append(brk.code)
                                    elif change.field == "physicalType":
                                        b_phys = change.before
                                        c_phys = change.after
                                        if _is_physical_type_narrowing(b_phys, c_phys):
                                            brk = BreakingChange(
                                                code=GovernanceReasonCode.PHYSICAL_TYPE_NARROWED,
                                                path=change.path,
                                                message=f"Physical type narrowed from {b_phys!r} to {c_phys!r}",
                                            )
                                            change_breaks.append(brk)
                                            change_reasons.append(brk.code)
                                        if decimal_precision_reduction(c_phys, b_phys):
                                            brk = BreakingChange(
                                                code=GovernanceReasonCode.DECIMAL_PRECISION_REDUCED,
                                                path=change.path,
                                                message=f"Decimal precision reduced from {b_phys!r} to {c_phys!r}",
                                            )
                                            change_breaks.append(brk)
                                            change_reasons.append(brk.code)
                                        if decimal_scale_reduction(c_phys, b_phys):
                                            brk = BreakingChange(
                                                code=GovernanceReasonCode.DECIMAL_SCALE_REDUCED,
                                                path=change.path,
                                                message=f"Decimal scale reduced from {b_phys!r} to {c_phys!r}",
                                            )
                                            change_breaks.append(brk)
                                            change_reasons.append(brk.code)
                                    elif change.field == "required":
                                        if change.before is False and change.after is True:
                                            brk = BreakingChange(
                                                code=GovernanceReasonCode.REQUIRED_TIGHTENED,
                                                path=change.path,
                                                message="Required flag tightened from False to True",
                                            )
                                            change_breaks.append(brk)
                                            change_reasons.append(brk.code)
                                        elif change.before is True and change.after is not True:
                                            non_weakening_violation = True
                                            brk = BreakingChange(
                                                code=GovernanceReasonCode.REQUIRED_RELAXED,
                                                path=change.path,
                                                message="Required flag relaxed from True to False",
                                            )
                                            change_breaks.append(brk)
                                            change_reasons.append(brk.code)
                                    elif change.field == "primaryKey":
                                        before_pk = bool(change.before)
                                        after_pk = bool(change.after)
                                        if before_pk != after_pk:
                                            base_has_pk = _schema_has_active_primary_key(
                                                base_schema,
                                                schema_status=schema_status,
                                            )
                                            if base_has_pk or before_pk:
                                                non_weakening_violation = True
                                                brk = BreakingChange(
                                                    code=GovernanceReasonCode.PRIMARY_KEY_MUTATED,
                                                    path=change.path,
                                                    message=f"Primary key attribute '{change.field}' mutated from {change.before!r} to {change.after!r}",
                                                )
                                                change_breaks.append(brk)
                                                change_reasons.append(brk.code)
                                            else:
                                                brk = BreakingChange(
                                                    code=GovernanceReasonCode.PRIMARY_KEY_TIGHTENED,
                                                    path=change.path,
                                                    message=f"Initial primary key declared on '{change.path}' (tightening; existing data may violate uniqueness)",
                                                )
                                                change_breaks.append(brk)
                                                change_reasons.append(brk.code)
                                    elif change.field == "primaryKeyPosition":
                                        before_unset = _is_unset_pk_position(change.before)
                                        after_unset = _is_unset_pk_position(change.after)
                                        if before_unset and after_unset:
                                            pass
                                        else:
                                            base_has_pk = _schema_has_active_primary_key(
                                                base_schema,
                                                schema_status=schema_status,
                                            )
                                            cand_schema = cand_schema_index.get(schema_id)
                                            cand_props = (
                                                build_property_index(schema_id, cand_schema.properties or [])
                                                if cand_schema is not None
                                                else {}
                                            )
                                            cand_prop = cand_props.get((schema_id, prop_name))
                                            cand_declares_pk = bool(getattr(cand_prop, "primaryKey", False))
                                            is_initial_pk_tightening = (
                                                not base_has_pk
                                                and before_unset
                                                and not after_unset
                                                and cand_declares_pk
                                            )
                                            if not is_initial_pk_tightening:
                                                non_weakening_violation = True
                                                brk = BreakingChange(
                                                    code=GovernanceReasonCode.PRIMARY_KEY_MUTATED,
                                                    path=change.path,
                                                    message=f"Primary key attribute '{change.field}' mutated from {change.before!r} to {change.after!r}",
                                                )
                                                change_breaks.append(brk)
                                                change_reasons.append(brk.code)
                                    elif change.field == "enum":
                                        base_set = set(change.before) if isinstance(change.before, (list, tuple)) else set()
                                        cand_set = set(change.after) if isinstance(change.after, (list, tuple)) else set()
                                        if base_set and not cand_set:
                                            non_weakening_violation = True
                                            brk = BreakingChange(
                                                code=GovernanceReasonCode.ENUM_CONSTRAINT_DROPPED,
                                                path=change.path,
                                                message="Enum constraint dropped from governed property",
                                            )
                                            change_breaks.append(brk)
                                            change_reasons.append(brk.code)
                                        elif base_set and not base_set.issubset(cand_set):
                                            non_weakening_violation = True
                                            brk = BreakingChange(
                                                code=GovernanceReasonCode.ENUM_VALUES_REMOVED,
                                                path=change.path,
                                                message="Enum values reduced",
                                            )
                                            change_breaks.append(brk)
                                            change_reasons.append(brk.code)
                                        if base_set:
                                            added_vals = sorted(str(v) for v in (cand_set - base_set))
                                            if added_vals:
                                                col_key = f"{schema_id}.{prop_name}".lower()
                                                if normalized_evidence is not None:
                                                    observed = normalized_evidence.get(col_key)
                                                    unsubstantiated = [
                                                        v for v in added_vals if observed is None or v not in observed
                                                    ]
                                                    verified = [
                                                        v for v in added_vals if observed is not None and v in observed
                                                    ]
                                                    if unsubstantiated:
                                                        evidence_violation = True
                                                        non_weakening_violation = True
                                                        brk = BreakingChange(
                                                            code=GovernanceReasonCode.UNSUBSTANTIATED_ENUM_EXPANSION,
                                                            path=change.path,
                                                            message=(
                                                                f"Unsubstantiated enum expansion on '{col_key}': "
                                                                f"{unsubstantiated} not observed in upstream evidence"
                                                            ),
                                                        )
                                                        change_breaks.append(brk)
                                                        change_reasons.append(brk.code)
                                                    if verified:
                                                        brk = BreakingChange(
                                                            code=GovernanceReasonCode.ENUM_VALUES_ADDED,
                                                            path=change.path,
                                                            message=(
                                                                f"Evidence-backed enum expansion on '{col_key}': "
                                                                f"{verified} requires governance review"
                                                            ),
                                                        )
                                                        change_breaks.append(brk)
                                                        change_reasons.append(brk.code)
                                                else:
                                                    brk = BreakingChange(
                                                        code=GovernanceReasonCode.ENUM_VALUES_ADDED,
                                                        path=change.path,
                                                        message=f"Enum values added on '{col_key}': {added_vals} requires governance review",
                                                    )
                                                    change_breaks.append(brk)
                                                    change_reasons.append(brk.code)

            elif change.entity_type == GovernanceEntityType.QUALITY:
                if change.change_type == GovernanceChangeType.REMOVE:
                    non_weakening_violation = True
                    brk = BreakingChange(
                        code=GovernanceReasonCode.QUALITY_RULE_REMOVED,
                        path=change.path,
                        message="Governed quality/invariant rule removed from active contract",
                    )
                    change_breaks.append(brk)
                    change_reasons.append(brk.code)
                elif change.change_type == GovernanceChangeType.MODIFY and _is_quality_rule_weakened(
                    change.before, change.after
                ):
                    non_weakening_violation = True
                    brk = BreakingChange(
                        code=GovernanceReasonCode.QUALITY_RULE_WEAKENED,
                        path=change.path,
                        message="Governed quality/invariant rule weakened (tolerance widened or bound relaxed)",
                    )
                    change_breaks.append(brk)
                    change_reasons.append(brk.code)

            if any(
                b.code
                in (
                    GovernanceReasonCode.SCHEMA_REMOVED,
                    GovernanceReasonCode.PROPERTY_REMOVED,
                    GovernanceReasonCode.RELATIONSHIP_REMOVED,
                    GovernanceReasonCode.LOGICAL_TYPE_CHANGED,
                    GovernanceReasonCode.PHYSICAL_TYPE_NARROWED,
                    GovernanceReasonCode.DECIMAL_PRECISION_REDUCED,
                    GovernanceReasonCode.DECIMAL_SCALE_REDUCED,
                )
                for b in change_breaks
            ):
                non_weakening_violation = True

        breaks.extend(change_breaks)
        sorted_reasons = tuple(sorted(set(change_reasons), key=lambda r: r.value))
        annotated_changes.append(
            change.model_copy(
                update={
                    "breaking": bool(change_breaks) or change.breaking,
                    "reason_codes": sorted_reasons,
                }
            )
        )

    if breaks:
        LOGGER.info(
            "Policy evaluation found %d breaking changes for contract %s",
            len(breaks),
            base_contract.id,
        )
    else:
        LOGGER.debug(
            "Policy evaluation passed with no breaking changes for contract %s",
            base_contract.id,
        )

    return PolicyEvaluation(
        valid=not breaks,
        breaking_changes=breaks,
        id_violation=id_violation,
        version_violation=version_violation,
        evidence_violation=evidence_violation,
        non_weakening_violation=non_weakening_violation,
        annotated_changes=tuple(annotated_changes),
    )


def _is_quality_rule_weakened(before: Any, after: Any) -> bool:
    """Detect tolerance widening or upper/lower bound relaxation on ODCS quality rules."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    for upper_key in ("mustBeLessOrEqualTo", "mustBeLessThan", "tolerance"):
        b_val = before.get(upper_key)
        a_val = after.get(upper_key)
        if isinstance(b_val, (int, float)):
            if a_val is None:
                return True
            if isinstance(a_val, (int, float)) and float(a_val) > float(b_val) + 1e-12:
                return True
    for lower_key in ("mustBeGreaterOrEqualTo", "mustBeGreaterThan"):
        b_val = before.get(lower_key)
        a_val = after.get(lower_key)
        if isinstance(b_val, (int, float)):
            if a_val is None:
                return True
            if isinstance(a_val, (int, float)) and float(a_val) < float(b_val) - 1e-12:
                return True
    if before.get("required") is True and after.get("required") is not True:
        return True
    return False


def _is_physical_type_narrowing(base_physical: Any, target_physical: Any) -> bool:
    if not isinstance(base_physical, str) or not isinstance(target_physical, str):
        return False

    base_type = base_physical.strip().lower()
    target_type = target_physical.strip().lower()
    if base_type == target_type:
        return False

    base_family = _physical_type_family(base_type)
    target_family = _physical_type_family(target_type)
    if base_family != target_family:
        return False

    base_width = _type_width(base_type)
    target_width = _type_width(target_type)
    if base_width is None or target_width is None:
        return False
    return target_width < base_width


def _physical_type_family(physical_type: str) -> str:
    if physical_type.startswith(("varchar", "char", "string", "text")):
        return "string"
    if physical_type.startswith(("varbinary", "binary")):
        return "binary"
    if physical_type.startswith(("tinyint", "smallint", "int", "integer", "bigint")):
        return "integer"
    return physical_type.split("(", 1)[0]


def _type_width(physical_type: str) -> int | None:
    integer_widths = {
        "tinyint": 8,
        "smallint": 16,
        "int": 32,
        "integer": 32,
        "bigint": 64,
    }
    if physical_type in integer_widths:
        return integer_widths[physical_type]

    string_match = re.match(r"^(?:var)?char\((\d+)\)$", physical_type)
    if string_match:
        return int(string_match.group(1))

    binary_match = re.match(r"^(?:var)?binary\((\d+)\)$", physical_type)
    if binary_match:
        return int(binary_match.group(1))

    return None


def _is_unset_pk_position(value: Any) -> bool:
    """Return True for ODCS sentinel values representing 'not a primary key position' (None or <= 0)."""
    if value is None:
        return True
    if isinstance(value, int) and not isinstance(value, bool):
        return value <= 0
    return False


def _schema_has_active_primary_key(
    schema_obj: Any,
    *,
    schema_status: LifecycleStatus,
) -> bool:
    """Return True iff the schema object declares at least one active-scope primary-key property."""
    for prop in getattr(schema_obj, "properties", None) or []:
        prop_status = resolve_property_lifecycle(prop, parent_lifecycle=schema_status)
        if not participates_in_breaking_checks(prop_status):
            continue
        if bool(getattr(prop, "primaryKey", False)):
            return True
        if not _is_unset_pk_position(getattr(prop, "primaryKeyPosition", None)):
            return True
    return False
