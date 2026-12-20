"""Deterministic governed-desired-state to observed-state reconciliation."""

from __future__ import annotations

from collections.abc import Sequence

from open_data_contract_standard.model import OpenDataContractStandard, SchemaObject

from semapact.exceptions import ValidationError
from semapact.lifecycle.identity import build_schema_index, normalize_identity_name
from semapact.observation.fingerprint import fingerprint_observed_state
from semapact.observation.models import ObservedAsset, ObservedPlatformState
from semapact.observation.providers import RuntimeAssetBinding
from semapact.reconciliation.models import (
    ReconciliationDifference,
    ReconciliationDifferenceType,
    ReconciliationResult,
    ReconciliationSubject,
    RuntimeReasonCode,
)
from semapact.reconciliation.system_columns import (
    ExcludedSystemColumn,
    SystemColumnExclusionPolicy,
)
from semapact.schema import (
    PassThroughSchemaMapper,
    SchemaDifference,
    SchemaMapper,
    SchemaSnapshot,
    build_physical_property_bindings,
    compare_schema_snapshots,
)

_PASSTHROUGH_SCHEMA_MAPPER = PassThroughSchemaMapper()

_REASON_CODE_BY_RAW_DIFFERENCE: dict[
    tuple[ReconciliationDifferenceType, ReconciliationSubject], RuntimeReasonCode
] = {
    (ReconciliationDifferenceType.UNEXPECTED, ReconciliationSubject.ASSET): RuntimeReasonCode.RUNTIME_SCHEMA_ADDED,
    (ReconciliationDifferenceType.MISSING, ReconciliationSubject.ASSET): RuntimeReasonCode.RUNTIME_SCHEMA_REMOVED,
    (ReconciliationDifferenceType.UNEXPECTED, ReconciliationSubject.PROPERTY): RuntimeReasonCode.RUNTIME_PROPERTY_ADDED,
    (ReconciliationDifferenceType.MISSING, ReconciliationSubject.PROPERTY): RuntimeReasonCode.RUNTIME_PROPERTY_REMOVED,
    (ReconciliationDifferenceType.MISMATCH, ReconciliationSubject.PHYSICAL_TYPE): RuntimeReasonCode.RUNTIME_PHYSICAL_TYPE_CHANGED,
    (ReconciliationDifferenceType.MISMATCH, ReconciliationSubject.NULLABILITY): RuntimeReasonCode.RUNTIME_REQUIRED_CHANGED,
}


def reconcile_governed_contract(
    contract: OpenDataContractStandard,
    observation: ObservedPlatformState,
    *,
    asset_bindings: Sequence[RuntimeAssetBinding] | None = None,
    schema_mapper: SchemaMapper | None = None,
    system_column_exclusions: SystemColumnExclusionPolicy | None = None,
) -> ReconciliationResult:
    """Compare governed ODCS desired state with platform-neutral observed state.

    Shared schema mapping projects both source models into normalized snapshots.
    The shared comparator finds raw schema facts exactly once. Reconciliation
    projects those facts into stable runtime reason codes.

    Optional `system_column_exclusions` must be explicitly supplied by a trusted
    caller or profile and only excludes observed-only extra properties (never
    governed properties declared in the contract).
    """
    governed_assets = build_schema_index(contract)
    mapper = schema_mapper or _PASSTHROUGH_SCHEMA_MAPPER
    desired_uses_physical_identity = schema_mapper is not None
    if asset_bindings is None:
        observed_assets = _build_observed_asset_index(observation)
    else:
        observed_assets = _build_bound_observed_asset_index(
            observation=observation,
            governed_keys=set(governed_assets),
            bindings=asset_bindings,
        )

    comparison = compare_schema_snapshots(
        _governed_snapshot(
            governed_assets,
            mapper=mapper,
            rebind_physical_identity=desired_uses_physical_identity,
        ),
        _observed_snapshot(
            governed_assets=governed_assets,
            observed_assets=observed_assets,
            mapper=mapper,
        ),
    )

    differences: list[ReconciliationDifference] = []
    excluded_columns: list[ExcludedSystemColumn] = []
    for item in comparison.differences:
        diff = _reconciliation_difference(item)
        if (
            system_column_exclusions is not None
            and diff.reason_code is RuntimeReasonCode.RUNTIME_PROPERTY_ADDED
            and diff.property_identity is not None
        ):
            matched_rule = system_column_exclusions.match(
                asset_identity=diff.asset_identity,
                property_identity=diff.property_identity,
            )
            if matched_rule is not None:
                excluded_columns.append(
                    ExcludedSystemColumn(
                        asset_identity=diff.asset_identity,
                        property_identity=diff.property_identity,
                        path=diff.path,
                        reason=matched_rule.reason,
                    )
                )
                continue
        differences.append(diff)

    excluded_columns.sort(key=lambda col: (col.asset_identity, col.property_identity))

    return ReconciliationResult(
        contract_id=_required_contract_text(getattr(contract, "id", None), field="id"),
        contract_version=_required_contract_text(getattr(contract, "version", None), field="version"),
        observation_source_identifier=observation.source_identifier,
        observation_fingerprint=observation.fingerprint or fingerprint_observed_state(observation),
        differences=tuple(differences),
        unverified_paths=comparison.unverified_paths,
        excluded_system_columns=tuple(excluded_columns),
    )


def _governed_snapshot(
    governed_assets: dict[str, SchemaObject],
    *,
    mapper: SchemaMapper,
    rebind_physical_identity: bool,
) -> SchemaSnapshot:
    assets = []
    for asset_key, governed_schema in governed_assets.items():
        mapped = mapper.map_desired_asset(
            governed_schema,
            asset_identity=asset_key,
        )
        if rebind_physical_identity:
            property_bindings = build_physical_property_bindings(
                governed_schema.properties or []
            )
            mapped = mapped.model_copy(
                update={
                    "properties": tuple(
                        prop.model_copy(
                            update={
                                "identity": property_bindings.get(
                                    prop.identity.casefold(),
                                    prop.identity,
                                )
                            }
                        )
                        for prop in mapped.properties
                    )
                }
            )
        assets.append(mapped)
    return SchemaSnapshot(assets=tuple(assets))


def _observed_snapshot(
    *,
    governed_assets: dict[str, SchemaObject],
    observed_assets: dict[str, ObservedAsset],
    mapper: SchemaMapper,
) -> SchemaSnapshot:
    assets = []
    for asset_key, observed_asset in observed_assets.items():
        governed_schema = governed_assets.get(asset_key)
        property_bindings = (
            None
            if governed_schema is None
            else build_physical_property_bindings(
                governed_schema.properties or []
            )
        )
        assets.append(
            mapper.map_observed_asset(
                observed_asset,
                asset_identity=asset_key,
                property_bindings=property_bindings,
            )
        )
    return SchemaSnapshot(assets=tuple(assets))


def _reconciliation_difference(
    difference: SchemaDifference,
) -> ReconciliationDifference:
    return ReconciliationDifference(
        difference_type=difference.difference_type,
        subject=difference.subject,
        reason_code=_runtime_reason_code(
            difference_type=difference.difference_type,
            subject=difference.subject,
        ),
        path=difference.path,
        asset_identity=difference.asset_identity,
        property_identity=difference.property_identity,
        expected=difference.expected,
        observed=difference.observed,
    )


def _build_observed_asset_index(
    observation: ObservedPlatformState,
) -> dict[str, ObservedAsset]:
    index: dict[str, ObservedAsset] = {}
    for asset in observation.assets:
        key = normalize_identity_name(asset.identity.asset, "Observed asset")
        if key in index:
            raise ValidationError(
                f"Duplicate canonical observed asset identity found: '{key}'"
            )
        index[key] = asset
    return index


def _build_bound_observed_asset_index(
    *,
    observation: ObservedPlatformState,
    governed_keys: set[str],
    bindings: Sequence[RuntimeAssetBinding],
) -> dict[str, ObservedAsset]:
    binding_by_governed: dict[str, RuntimeAssetBinding] = {}
    bound_runtime_keys: set[tuple[str, ...]] = set()

    for binding in bindings:
        governed_key = normalize_identity_name(
            binding.governed_asset,
            "Runtime binding governed asset",
        )
        if governed_key in binding_by_governed:
            raise ValidationError(
                f"Duplicate runtime binding for governed asset: '{governed_key}'"
            )
        if binding.observed_asset.platform.casefold() != observation.platform.casefold():
            raise ValidationError(
                "Runtime binding platform must match observed platform state"
            )
        runtime_key = binding.observed_asset.canonical_key
        if runtime_key in bound_runtime_keys:
            raise ValidationError(
                "Multiple governed assets cannot bind to one runtime asset"
            )
        bound_runtime_keys.add(runtime_key)
        binding_by_governed[governed_key] = binding

    binding_keys = set(binding_by_governed)
    if binding_keys != governed_keys:
        missing = sorted(governed_keys - binding_keys)
        unexpected = sorted(binding_keys - governed_keys)
        raise ValidationError(
            "Runtime bindings must cover exactly the governed data-product assets; "
            f"missing={missing}, unexpected={unexpected}"
        )

    observed_by_runtime: dict[tuple[str, ...], ObservedAsset] = {}
    for asset in observation.assets:
        runtime_key = asset.identity.canonical_key
        if runtime_key in observed_by_runtime:
            raise ValidationError(
                "Duplicate canonical observed runtime asset identity found: "
                f"{runtime_key}"
            )
        observed_by_runtime[runtime_key] = asset

    unbound_runtime = sorted(set(observed_by_runtime) - bound_runtime_keys)
    if unbound_runtime:
        raise ValidationError(
            "Observed state contains assets outside the explicit runtime product bindings"
        )

    index: dict[str, ObservedAsset] = {}
    for governed_key, binding in binding_by_governed.items():
        observed_asset = observed_by_runtime.get(binding.observed_asset.canonical_key)
        if observed_asset is not None:
            index[governed_key] = observed_asset
    return index


def _runtime_reason_code(
    *,
    difference_type: ReconciliationDifferenceType,
    subject: ReconciliationSubject,
) -> RuntimeReasonCode:
    reason_code = _REASON_CODE_BY_RAW_DIFFERENCE.get((difference_type, subject))
    if reason_code is None:
        raise ValueError(
            "Unsupported runtime difference combination: "
            f"{difference_type.value}/{subject.value}"
        )
    return reason_code


def _required_contract_text(value: object, *, field: str) -> str:
    if value is None:
        raise ValidationError(
            f"Governed desired-state contract {field} is required for reconciliation"
        )
    text = str(value).strip()
    if not text:
        raise ValidationError(
            f"Governed desired-state contract {field} is required for reconciliation"
        )
    return text
