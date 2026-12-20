"""TDD tests for trusted, explicit, narrow system-column exclusion in reconciliation."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from open_data_contract_standard.model import (
    CustomProperty,
    OpenDataContractStandard,
    SchemaObject,
    SchemaProperty,
    Server,
)
from pydantic import ValidationError as PydanticValidationError

from semapact.application.services.reconciliation import ReconciliationService
from semapact.observation import (
    ObservedAsset,
    ObservedAssetIdentity,
    ObservedPlatformState,
    ObservedProperty,
    ObservedPropertyIdentity,
    RuntimeAssetBinding,
    RuntimeProviderRegistry,
)
from semapact.reconciliation import (
    RuntimeDriftStatus,
    RuntimeReasonCode,
    SystemColumnExclusionPolicy,
    SystemColumnRule,
    classify_reconciliation_status,
    reconcile_governed_contract,
)
from semapact.utils.yaml_utils import dump_yaml

_ORDERS_ID = ObservedAssetIdentity(
    platform="databricks",
    namespace=("pilot", "tst"),
    asset="orders",
)
_CUSTOMERS_ID = ObservedAssetIdentity(
    platform="databricks",
    namespace=("pilot", "tst"),
    asset="customers",
)


def _obs_prop(
    asset_id: ObservedAssetIdentity,
    name: str,
    physical_type: str = "string",
    nullable: bool = True,
) -> ObservedProperty:
    return ObservedProperty(
        identity=ObservedPropertyIdentity(asset=asset_id, property=name),
        physical_type=physical_type,
        nullable=nullable,
    )


def _contract_with_orders_and_customers(
    *,
    include_governed_ingested_at: bool = False,
    untrusted_custom_properties: list[CustomProperty] | None = None,
) -> OpenDataContractStandard:
    order_props = [
        SchemaProperty(name="order_id", physicalType="string", required=True),
        SchemaProperty(name="amount", physicalType="double", required=False),
    ]
    if include_governed_ingested_at:
        order_props.append(
            SchemaProperty(name="_ingested_at", physicalType="timestamp", required=True)
        )
    return OpenDataContractStandard(
        apiVersion="v3.1.0",
        kind="DataContract",
        id="orders-product",
        name="Orders Product",
        version="1.0.0",
        status="active",
        servers=[
            Server(
                server="tst",
                type="databricks",
                host="https://dbc.example.com",
                catalog="pilot",
                schema="tst",
            )
        ],
        schema=[
            SchemaObject(name="orders", properties=order_props),
            SchemaObject(
                name="customers",
                properties=[
                    SchemaProperty(name="customer_id", physicalType="string", required=True)
                ],
            ),
        ],
        customProperties=untrusted_custom_properties,
    )


def _observed_state(
    *,
    order_extra_columns: tuple[ObservedProperty, ...] = (),
    customer_extra_columns: tuple[ObservedProperty, ...] = (),
    ingested_at_type: str | None = None,
) -> ObservedPlatformState:
    order_props = [
        _obs_prop(_ORDERS_ID, "order_id", "string", False),
        _obs_prop(_ORDERS_ID, "amount", "double", True),
    ]
    if ingested_at_type is not None:
        order_props.append(_obs_prop(_ORDERS_ID, "_ingested_at", ingested_at_type, False))
    order_props.extend(order_extra_columns)

    customer_props = [
        _obs_prop(_CUSTOMERS_ID, "customer_id", "string", False),
        *customer_extra_columns,
    ]
    return ObservedPlatformState(
        platform="databricks",
        source_identifier="https://dbc.example.com",
        captured_at=datetime(2026, 12, 20, 0, 0, tzinfo=UTC),
        assets=(
            ObservedAsset(identity=_ORDERS_ID, properties=tuple(order_props)),
            ObservedAsset(identity=_CUSTOMERS_ID, properties=tuple(customer_props)),
        ),
    )


def test_system_column_policy_rejects_wildcards_empty_names_and_untrusted_sources() -> None:
    for bad_col in ("", "   ", "*", "_load_*", "col?", "col%", "col name", "a.b"):
        with pytest.raises(PydanticValidationError):
            SystemColumnRule(column_name=bad_col)

    for bad_asset in ("", "   ", "*", "orders_*"):
        with pytest.raises(PydanticValidationError):
            SystemColumnRule(column_name="_load_type", asset_identity=bad_asset)

    # Only explicit_caller or trusted_profile is allowed as policy source
    with pytest.raises(PydanticValidationError):
        SystemColumnExclusionPolicy(
            source="contract",  # type: ignore[arg-type]
            rules=(SystemColumnRule(column_name="_load_type"),),
        )


def test_declared_system_columns_do_not_trigger_drift_while_undeclared_columns_still_do() -> None:
    contract = _contract_with_orders_and_customers()
    policy = SystemColumnExclusionPolicy(
        source="trusted_profile",
        rules=(
            SystemColumnRule(column_name="_load_type", reason="ingestion_metadata"),
            SystemColumnRule(column_name="_ingested_at", reason="ingestion_metadata"),
        ),
    )
    obs_clean = _observed_state(
        order_extra_columns=(
            _obs_prop(_ORDERS_ID, "_LOAD_TYPE", "string", True),
            _obs_prop(_ORDERS_ID, "_ingested_at", "timestamp", True),
        ),
    )
    res_clean = reconcile_governed_contract(
        contract, obs_clean, system_column_exclusions=policy
    )
    assert classify_reconciliation_status(res_clean) == RuntimeDriftStatus.IN_SYNC
    assert res_clean.differences == ()
    assert [(c.asset_identity, c.property_identity) for c in res_clean.excluded_system_columns] == [
        ("orders", "_ingested_at"),
        ("orders", "_load_type"),
    ]

    # An undeclared extra column MUST still trigger DRIFT
    obs_drifted = _observed_state(
        order_extra_columns=(
            _obs_prop(_ORDERS_ID, "_load_type", "string", True),
            _obs_prop(_ORDERS_ID, "_undeclared_extra", "string", True),
        ),
    )
    res_drifted = reconcile_governed_contract(
        contract, obs_drifted, system_column_exclusions=policy
    )
    assert classify_reconciliation_status(res_drifted) == RuntimeDriftStatus.DRIFT
    assert len(res_drifted.differences) == 1
    assert res_drifted.differences[0].reason_code == RuntimeReasonCode.RUNTIME_PROPERTY_ADDED
    assert res_drifted.differences[0].property_identity == "_undeclared_extra"
    assert [c.property_identity for c in res_drifted.excluded_system_columns] == ["_load_type"]


def test_asset_scoped_system_column_rule_only_applies_to_declared_asset() -> None:
    contract = _contract_with_orders_and_customers()
    policy = SystemColumnExclusionPolicy(
        source="explicit_caller",
        rules=(
            SystemColumnRule(column_name="_batch_id", asset_identity="orders"),
        ),
    )
    obs = _observed_state(
        order_extra_columns=(_obs_prop(_ORDERS_ID, "_batch_id"),),
        customer_extra_columns=(_obs_prop(_CUSTOMERS_ID, "_batch_id"),),
    )
    res = reconcile_governed_contract(contract, obs, system_column_exclusions=policy)
    assert classify_reconciliation_status(res) == RuntimeDriftStatus.DRIFT
    assert len(res.differences) == 1
    assert res.differences[0].asset_identity == "customers"
    assert res.differences[0].property_identity == "_batch_id"
    assert [(c.asset_identity, c.property_identity) for c in res.excluded_system_columns] == [
        ("orders", "_batch_id")
    ]


def test_candidate_contract_cannot_self_exempt_columns_via_custom_properties() -> None:
    # Even if an untrusted agent embeds systemColumns in the candidate ODCS contract,
    # reconciliation MUST ignore it and fail closed with DRIFT.
    contract = _contract_with_orders_and_customers(
        untrusted_custom_properties=[
            CustomProperty(property="semapact.systemColumns", value=["_rogue_col"]),
            CustomProperty(property="systemColumns", value="_rogue_col"),
        ]
    )
    obs = _observed_state(order_extra_columns=(_obs_prop(_ORDERS_ID, "_rogue_col"),))
    res = reconcile_governed_contract(contract, obs)
    assert classify_reconciliation_status(res) == RuntimeDriftStatus.DRIFT
    assert len(res.differences) == 1
    assert res.differences[0].property_identity == "_rogue_col"
    assert res.excluded_system_columns == ()


def test_governed_column_is_never_exempted_even_if_listed_in_system_column_policy() -> None:
    contract = _contract_with_orders_and_customers(include_governed_ingested_at=True)
    policy = SystemColumnExclusionPolicy(
        source="trusted_profile",
        rules=(SystemColumnRule(column_name="_ingested_at"),),
    )
    # Observed _ingested_at has WRONG physical type (string instead of timestamp)
    obs = _observed_state(ingested_at_type="string")
    res = reconcile_governed_contract(contract, obs, system_column_exclusions=policy)
    assert classify_reconciliation_status(res) == RuntimeDriftStatus.DRIFT
    assert any(
        d.property_identity == "_ingested_at"
        and d.reason_code == RuntimeReasonCode.RUNTIME_PHYSICAL_TYPE_CHANGED
        for d in res.differences
    )
    assert res.excluded_system_columns == ()


def test_reconciliation_service_forwards_explicit_system_column_policy(tmp_path: Path) -> None:
    contract = _contract_with_orders_and_customers()
    contract_path = dump_yaml(contract, tmp_path / "orders.yaml")
    obs = _observed_state(order_extra_columns=(_obs_prop(_ORDERS_ID, "_load_type"),))

    class StubProvider:
        key = "databricks"

        def resolve_bindings(
            self, *, runtime_target: str, assets: tuple[object, ...]
        ) -> tuple[RuntimeAssetBinding, ...]:
            return (
                RuntimeAssetBinding(governed_asset="orders", observed_asset=_ORDERS_ID),
                RuntimeAssetBinding(governed_asset="customers", observed_asset=_CUSTOMERS_ID),
            )

        def observe(self, *, bindings: tuple[RuntimeAssetBinding, ...]) -> ObservedPlatformState:
            return obs

    registry = RuntimeProviderRegistry()
    registry.register(StubProvider())  # type: ignore[arg-type]
    service = ReconciliationService(provider_registry=registry)

    # Without explicit policy -> DRIFT
    without_policy = service.reconcile(contract_path=str(contract_path), server_name="tst")
    assert without_policy.status == RuntimeDriftStatus.DRIFT

    # With explicit trusted policy -> IN_SYNC
    policy = SystemColumnExclusionPolicy(
        source="trusted_profile",
        rules=(SystemColumnRule(column_name="_load_type"),),
    )
    with_policy = service.reconcile(
        contract_path=str(contract_path),
        server_name="tst",
        system_column_exclusions=policy,
    )
    assert with_policy.status == RuntimeDriftStatus.IN_SYNC
    assert [c.property_identity for c in with_policy.result.excluded_system_columns] == ["_load_type"]
