"""Platform-neutral read-side drift observation models for structural and value-domain shifts.

Observation drift reports capture what external data sources report at a point in time.
They never mutate governed ODCS contracts directly; instead, they supply verifiable
read-only evidence for governance evaluation and explicit evolution proposals.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field


class DriftObservationModel(BaseModel):
    """Shared immutable base for read-side drift observation models."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class EnumProbeSpec(DriftObservationModel):
    """Specification for probing categorical / enum domain expansion."""

    table_name: str
    column_name: str
    filter_sql: str | None = None


class SignProbeSpec(DriftObservationModel):
    """Specification for probing numeric sign / polarity regime shifts."""

    table_name: str
    column_name: str
    filter_sql: str | None = None


class KeyProbeSpec(DriftObservationModel):
    """Specification for probing key multiplicity / version duplication."""

    table_name: str
    key_columns: list[str]
    filter_sql: str | None = None


class TableSchemaDiff(DriftObservationModel):
    """Structural schema diff for one common table between baseline and candidate snapshots."""

    table_name: str
    columns_added: list[str]
    columns_removed: list[str]
    column_type_changes: dict[str, tuple[str, str]]
    column_order_changed: bool


class EnumDomainDrift(DriftObservationModel):
    """Categorical domain shift observed directly in read-only external data."""

    table_name: str
    column_name: str
    baseline_values: list[str]
    candidate_values: list[str]
    values_added: list[str]
    values_removed: list[str]
    candidate_value_counts: dict[str, int]


class SignRegimeDrift(DriftObservationModel):
    """Numeric polarity regime shift observed directly in read-only external data."""

    table_name: str
    column_name: str
    filter_sql: str | None = None
    baseline_min: float | None
    candidate_min: float | None
    baseline_negative_rows: int
    candidate_negative_rows: int
    negative_regime_emerged: bool


class KeyMultiplicityDrift(DriftObservationModel):
    """Key multiplicity / version duplication observation on candidate data."""

    table_name: str
    key_columns: list[str]
    total_rows: int
    distinct_keys: int
    duplication_factor: float
    has_duplicates: bool


class UpstreamDriftReport(DriftObservationModel):
    """Machine-auditable upstream sensor report covering DDL and DDL-invariant semantic drift."""

    baseline_dir: str
    candidate_dir: str
    checked_at_utc: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    tables_added: list[str]
    tables_removed: list[str]
    table_diffs: list[TableSchemaDiff]
    enum_drifts: list[EnumDomainDrift]
    sign_drifts: list[SignRegimeDrift]
    key_multiplicities: list[KeyMultiplicityDrift]
    has_structural_drift: bool
    has_semantic_drift: bool


def extract_mapped_enum_evidence(
    report: UpstreamDriftReport,
    lineage_map: Mapping[str, tuple[str, str]],
) -> dict[str, set[str]]:
    """Map observed upstream enum values from an UpstreamDriftReport to contract `table.column` keys."""
    raw_lookup: dict[tuple[str, str], set[str]] = {
        (e.table_name.lower(), e.column_name.upper()): set(e.candidate_values) for e in report.enum_drifts
    }
    evidence: dict[str, set[str]] = {}
    for target_key, (raw_table, raw_col) in lineage_map.items():
        observed = raw_lookup.get((raw_table.lower(), raw_col.upper()))
        if observed is not None:
            evidence[target_key] = set(observed)
    return evidence
