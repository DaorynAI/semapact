"""Versioned Public Control-Totals Contract schema and fail-closed SQL safety guards.

Pure domain module with zero runtime/database driver dependencies. Defines:
- ``ControlTotalsContract`` and ``ControlTotalSnapshot`` frozen Pydantic DTOs.
- Closed metric primitive and comparison/tolerance vocabularies covering Study 3
  T2/T3/T4 and Plane 5B control-total reconciliation.
- Single-authority SQL identifier, slice-predicate, and read-only SELECT guards
  reused by all runtime adapters (DuckDB, Databricks).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError

from semapact.exceptions import ValidationError
from semapact.schema.identifiers import validate_simple_sql_identifier
from semapact.utils.deterministic import canonical_compact_json
from semapact.verification.models import _SHA256_RE, VerificationModel

_EXPECTATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_FORBIDDEN_IDENTIFIER_KEYWORDS: frozenset[str] = frozenset(
    {
        "ALTER",
        "ATTACH",
        "BEGIN",
        "CALL",
        "COMMIT",
        "COPY",
        "CREATE",
        "DELETE",
        "DETACH",
        "DROP",
        "EXEC",
        "EXECUTE",
        "GRANT",
        "INSERT",
        "INSTALL",
        "INTO",
        "MERGE",
        "PRAGMA",
        "REPLACE",
        "REVOKE",
        "ROLLBACK",
        "TRANSACTION",
        "TRUNCATE",
        "UPDATE",
        "VACUUM",
    }
)

# Statement-level keywords forbidden in unquoted SQL / predicates (includes LOAD/EXPORT/IMPORT/SET/USE,
# while allowing quoted business columns such as "load", "export", "import" in generated SQL).
_FORBIDDEN_SQL_KEYWORDS: frozenset[str] = _FORBIDDEN_IDENTIFIER_KEYWORDS | frozenset(
    {"EXPORT", "IMPORT", "LOAD", "SET", "USE"}
)

_FORBIDDEN_PREDICATE_KEYWORDS: frozenset[str] = _FORBIDDEN_SQL_KEYWORDS | frozenset(
    {"UNION", "SELECT"}
)

_FORBIDDEN_SQL_KEYWORD_RE = re.compile(
    r"\b(" + "|".join(sorted(_FORBIDDEN_SQL_KEYWORDS)) + r")\b",
    re.IGNORECASE,
)

_FORBIDDEN_PREDICATE_KEYWORD_RE = re.compile(
    r"\b(" + "|".join(sorted(_FORBIDDEN_PREDICATE_KEYWORDS)) + r")\b",
    re.IGNORECASE,
)

_READONLY_START_RE = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)


def validate_sql_column_identifier(value: str, role: str = "column") -> str:
    """Validate one single-segment SQL column identifier and reject SQL keywords/injection."""
    if not isinstance(value, str):
        raise ValueError(f"{role} identifier must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{role} identifier must not be empty")
    try:
        validate_simple_sql_identifier(cleaned, role)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc
    if cleaned.upper() in _FORBIDDEN_IDENTIFIER_KEYWORDS:
        raise ValueError(f"Forbidden SQL keyword used as {role} identifier: {cleaned!r}")
    return cleaned


def validate_qualified_sql_identifier(value: str, role: str = "asset") -> str:
    """Validate a 1-to-3 segment qualified SQL table/view identifier (e.g. catalog.schema.table)."""
    if not isinstance(value, str):
        raise ValueError(f"{role} identifier must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{role} identifier must not be empty")
    parts = cleaned.split(".")
    if not (1 <= len(parts) <= 3):
        raise ValueError(
            f"Qualified {role} identifier must contain 1 to 3 dot-separated segments: {cleaned!r}"
        )
    validated_parts = [validate_sql_column_identifier(part, role) for part in parts]
    return ".".join(validated_parts)


def _mask_quoted_sql_segments(sql_fragment: str, role: str) -> str:
    """Validate balanced quotes and mask quoted literals/identifiers before keyword scanning."""
    out: list[str] = []
    idx = 0
    length = len(sql_fragment)
    while idx < length:
        ch = sql_fragment[idx]
        if ch in {"'", '"', "`"}:
            quote = ch
            idx += 1
            closed = False
            while idx < length:
                if sql_fragment[idx] == quote:
                    if idx + 1 < length and sql_fragment[idx + 1] == quote:
                        idx += 2
                        continue
                    closed = True
                    idx += 1
                    break
                idx += 1
            if not closed:
                raise ValueError(f"Unbalanced quote ({quote}) in {role}")
            out.append(" ")
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _check_balanced_parens(text: str, role: str) -> None:
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise ValueError(f"Unbalanced parentheses in {role}")
    if depth != 0:
        raise ValueError(f"Unbalanced parentheses in {role}")


def validate_slice_predicate(value: str | None) -> str | None:
    """Validate an optional read-only WHERE slice predicate against SQL injection."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("slice_predicate must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if "\x00" in cleaned or ";" in cleaned or "--" in cleaned or "/*" in cleaned or "*/" in cleaned:
        raise ValueError("slice_predicate contains forbidden SQL delimiter or comment token")
    masked = _mask_quoted_sql_segments(cleaned, "slice_predicate")
    _check_balanced_parens(masked, "slice_predicate")
    match = _FORBIDDEN_PREDICATE_KEYWORD_RE.search(masked)
    if match is not None:
        raise ValueError(
            f"slice_predicate contains forbidden SQL keyword {match.group(1).upper()!r}"
        )
    return cleaned


def assert_readonly_select_sql(sql: str) -> str:
    """Single-authority guard ensuring an executable SQL string is a single read-only SELECT."""
    if not isinstance(sql, str):
        raise ValidationError("SQL statement must be a string")
    cleaned = sql.strip()
    if not cleaned:
        raise ValidationError("Read-only SQL statement must not be empty")
    if "\x00" in cleaned or ";" in cleaned or "--" in cleaned or "/*" in cleaned or "*/" in cleaned:
        raise ValidationError(
            "Read-only SQL guard rejected forbidden delimiter, multi-statement, or comment token"
        )
    if _READONLY_START_RE.match(cleaned) is None:
        raise ValidationError(
            "Read-only SQL guard only permits SELECT or WITH ... SELECT statements"
        )
    try:
        masked = _mask_quoted_sql_segments(cleaned, "SQL statement")
        _check_balanced_parens(masked, "SQL statement")
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    match = _FORBIDDEN_SQL_KEYWORD_RE.search(masked)
    if match is not None:
        raise ValidationError(
            f"Read-only SQL guard rejected forbidden keyword {match.group(1).upper()!r}"
        )
    return cleaned


def _validate_finite_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} must be finite (got {value!r})")
    return numeric


class ControlTotalMetricType(str, Enum):
    """Closed vocabulary of supported read-only control-total aggregation primitives."""

    ROW_COUNT = "ROW_COUNT"
    NON_NULL_COUNT = "NON_NULL_COUNT"
    DISTINCT_KEY_COUNT = "DISTINCT_KEY_COUNT"
    SUM_AGGREGATE = "SUM_AGGREGATE"
    CONSERVATION_SUM = "CONSERVATION_SUM"
    ORPHAN_KEY_COUNT = "ORPHAN_KEY_COUNT"
    RATIO_AGGREGATE = "RATIO_AGGREGATE"


class ComparisonMode(str, Enum):
    """Closed vocabulary of deterministic tolerance and threshold comparison modes."""

    EXACT = "EXACT"
    ABS_TOL = "ABS_TOL"
    REL_TOL = "REL_TOL"
    MAX_THRESHOLD = "MAX_THRESHOLD"
    MIN_THRESHOLD = "MIN_THRESHOLD"


class ConservationTerm(VerificationModel):
    """One linear term ``coefficient * SUM(column)`` inside a CONSERVATION_SUM expectation."""

    column: str
    coefficient: float = 1.0

    @field_validator("column")
    @classmethod
    def _validate_column(cls, value: str) -> str:
        return validate_sql_column_identifier(value, "conservation column")

    @field_validator("coefficient", mode="before")
    @classmethod
    def _validate_coefficient(cls, value: Any) -> float:
        numeric = _validate_finite_float(value, "coefficient")
        if numeric == 0.0:
            raise ValueError("ConservationTerm coefficient must be non-zero")
        return numeric


class ReferenceSourceSpec(VerificationModel):
    """Same-workspace read-only Bronze table/view baseline specification."""

    asset: str
    metric_type: ControlTotalMetricType | None = None
    column: str | None = None
    key_columns: tuple[str, ...] = ()
    terms: tuple[ConservationTerm, ...] = ()
    numerator_column: str | None = None
    denominator_column: str | None = None
    slice_predicate: str | None = None

    @field_validator("asset")
    @classmethod
    def _validate_asset(cls, value: str) -> str:
        return validate_qualified_sql_identifier(value, "reference asset")

    @field_validator("column", "numerator_column", "denominator_column")
    @classmethod
    def _validate_optional_column(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_sql_column_identifier(value, "reference column")

    @field_validator("key_columns")
    @classmethod
    def _validate_key_columns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            validate_sql_column_identifier(col, "reference key column") for col in value
        )

    @field_validator("slice_predicate")
    @classmethod
    def _validate_slice_predicate(cls, value: str | None) -> str | None:
        return validate_slice_predicate(value)


class ControlTotalExpectation(VerificationModel):
    """One deterministic control-total expectation bound to a metric primitive and comparison."""

    expectation_id: str
    metric_type: ControlTotalMetricType
    comparison: ComparisonMode
    target_asset: str | None = None
    column: str | None = None
    key_columns: tuple[str, ...] = ()
    terms: tuple[ConservationTerm, ...] = ()
    reference_asset: str | None = None
    reference_key_columns: tuple[str, ...] = ()
    numerator_column: str | None = None
    denominator_column: str | None = None
    abs_tol: float | None = None
    rel_tol: float | None = None
    expected_value: float | None = None
    reference_source: ReferenceSourceSpec | None = None
    slice_predicate: str | None = None
    description: str = ""

    @field_validator("expectation_id")
    @classmethod
    def _validate_expectation_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not _EXPECTATION_ID_RE.match(cleaned):
            raise ValueError(
                f"Invalid expectation_id {value!r}; expected '^[A-Za-z0-9][A-Za-z0-9._-]*$'"
            )
        return cleaned

    @field_validator("target_asset", "reference_asset")
    @classmethod
    def _validate_optional_asset(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_qualified_sql_identifier(value, "asset")

    @field_validator("column", "numerator_column", "denominator_column")
    @classmethod
    def _validate_optional_col(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_sql_column_identifier(value, "column")

    @field_validator("key_columns", "reference_key_columns")
    @classmethod
    def _validate_key_cols(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cols = tuple(validate_sql_column_identifier(col, "key column") for col in value)
        if len(set(c.casefold() for c in cols)) != len(cols):
            raise ValueError("Duplicate key column specified in key_columns")
        return cols

    @field_validator("abs_tol", "rel_tol", mode="before")
    @classmethod
    def _validate_tolerance(cls, value: Any) -> float | None:
        if value is None:
            return None
        numeric = _validate_finite_float(value, "tolerance")
        if numeric < 0.0:
            raise ValueError(f"Tolerance must be >= 0 (got {numeric})")
        return numeric

    @field_validator("expected_value", mode="before")
    @classmethod
    def _validate_expected_value(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _validate_finite_float(value, "expected_value")

    @field_validator("slice_predicate")
    @classmethod
    def _validate_slice_predicate(cls, value: str | None) -> str | None:
        return validate_slice_predicate(value)

    @model_validator(mode="after")
    def _validate_semantics(self) -> ControlTotalExpectation:
        if self.expected_value is not None and self.reference_source is not None:
            raise ValueError(
                "expected_value and reference_source are mutually exclusive baseline modes"
            )
        self._validate_comparison_tolerances()
        self._validate_allowed_metric_fields()
        self._validate_required_metric_fields()
        if self.reference_source is not None:
            self._validate_reference_source(self.reference_source)
        return self

    def _validate_comparison_tolerances(self) -> None:
        if self.comparison is ComparisonMode.ABS_TOL:
            if self.abs_tol is None:
                raise ValueError("comparison=ABS_TOL requires non-negative abs_tol")
            if self.rel_tol is not None:
                raise ValueError("comparison=ABS_TOL does not accept rel_tol")
        elif self.comparison is ComparisonMode.REL_TOL:
            if self.rel_tol is None:
                raise ValueError("comparison=REL_TOL requires non-negative rel_tol")
            if self.abs_tol is not None:
                raise ValueError("comparison=REL_TOL does not accept abs_tol")
        elif self.abs_tol is not None or self.rel_tol is not None:
            raise ValueError(
                f"comparison={self.comparison.value} does not accept abs_tol or rel_tol"
            )

    def _validate_allowed_metric_fields(self) -> None:
        allowed_fields: dict[ControlTotalMetricType, frozenset[str]] = {
            ControlTotalMetricType.ROW_COUNT: frozenset(),
            ControlTotalMetricType.NON_NULL_COUNT: frozenset({"column"}),
            ControlTotalMetricType.SUM_AGGREGATE: frozenset({"column"}),
            ControlTotalMetricType.DISTINCT_KEY_COUNT: frozenset({"key_columns"}),
            ControlTotalMetricType.CONSERVATION_SUM: frozenset({"terms"}),
            ControlTotalMetricType.ORPHAN_KEY_COUNT: frozenset(
                {"key_columns", "reference_asset", "reference_key_columns"}
            ),
            ControlTotalMetricType.RATIO_AGGREGATE: frozenset(
                {"numerator_column", "denominator_column"}
            ),
        }
        metric_field_values: dict[str, Any] = {
            "column": self.column,
            "key_columns": self.key_columns,
            "terms": self.terms,
            "reference_asset": self.reference_asset,
            "reference_key_columns": self.reference_key_columns,
            "numerator_column": self.numerator_column,
            "denominator_column": self.denominator_column,
        }
        disallowed = sorted(
            name
            for name, val in metric_field_values.items()
            if val and name not in allowed_fields[self.metric_type]
        )
        if disallowed:
            raise ValueError(
                f"{self.metric_type.value} does not accept extraneous field(s): {', '.join(disallowed)}"
            )

    def _validate_required_metric_fields(self) -> None:
        mt = self.metric_type
        if mt in {
            ControlTotalMetricType.NON_NULL_COUNT,
            ControlTotalMetricType.SUM_AGGREGATE,
        }:
            if self.column is None:
                raise ValueError(f"{mt.value} requires 'column'")
        elif mt is ControlTotalMetricType.DISTINCT_KEY_COUNT:
            if not self.key_columns:
                raise ValueError("DISTINCT_KEY_COUNT requires non-empty 'key_columns'")
        elif mt is ControlTotalMetricType.CONSERVATION_SUM:
            if not self.terms:
                raise ValueError("CONSERVATION_SUM requires non-empty 'terms'")
        elif mt is ControlTotalMetricType.ORPHAN_KEY_COUNT:
            self._validate_orphan_key_fields()
        elif mt is ControlTotalMetricType.RATIO_AGGREGATE:
            if not self.numerator_column or not self.denominator_column:
                raise ValueError(
                    "RATIO_AGGREGATE requires both 'numerator_column' and 'denominator_column'"
                )

    def _validate_orphan_key_fields(self) -> None:
        if self.reference_source is not None:
            raise ValueError(
                "ORPHAN_KEY_COUNT does not support reference_source; use expected_value (e.g. 0.0)"
            )
        if not self.key_columns:
            raise ValueError("ORPHAN_KEY_COUNT requires non-empty 'key_columns'")
        if not self.reference_asset:
            raise ValueError("ORPHAN_KEY_COUNT requires 'reference_asset'")
        if self.reference_key_columns and len(self.reference_key_columns) != len(
            self.key_columns
        ):
            raise ValueError(
                "ORPHAN_KEY_COUNT requires reference_key_columns to match key_columns arity"
            )

    def _validate_reference_source(self, ref: ReferenceSourceSpec) -> None:
        ref_mt = ref.metric_type or self.metric_type
        if ref_mt is ControlTotalMetricType.ORPHAN_KEY_COUNT:
            raise ValueError(
                "reference_source cannot evaluate ORPHAN_KEY_COUNT as a baseline query"
            )
        if ref_mt in {
            ControlTotalMetricType.NON_NULL_COUNT,
            ControlTotalMetricType.SUM_AGGREGATE,
        } and not (ref.column or self.column):
            raise ValueError(f"reference_source with {ref_mt.value} requires 'column'")
        if ref_mt is ControlTotalMetricType.DISTINCT_KEY_COUNT and not (
            ref.key_columns or self.key_columns
        ):
            raise ValueError(
                "reference_source with DISTINCT_KEY_COUNT requires 'key_columns'"
            )
        if ref_mt is ControlTotalMetricType.CONSERVATION_SUM and not (
            ref.terms or self.terms
        ):
            raise ValueError(
                "reference_source with CONSERVATION_SUM requires 'terms'"
            )
        if ref_mt is ControlTotalMetricType.RATIO_AGGREGATE and not (
            (ref.numerator_column or self.numerator_column)
            and (ref.denominator_column or self.denominator_column)
        ):
            raise ValueError(
                "reference_source with RATIO_AGGREGATE requires 'numerator_column' and 'denominator_column'"
            )

    def effective_reference_key_columns(self) -> tuple[str, ...]:
        """Return reference key columns for ORPHAN_KEY_COUNT (defaulting to key_columns)."""
        return self.reference_key_columns or self.key_columns


class ControlTotalsContract(VerificationModel):
    """Versioned Public Control-Totals Contract governing one target asset and data slice."""

    spec_version: Literal["1"] = "1"
    contract_id: str
    target_asset: str
    data_slice: str
    slice_predicate: str | None = None
    expectations: tuple[ControlTotalExpectation, ...]

    @field_validator("contract_id", "data_slice")
    @classmethod
    def _require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Required ControlTotalsContract field must not be empty")
        return cleaned

    @field_validator("target_asset")
    @classmethod
    def _validate_target_asset(cls, value: str) -> str:
        return validate_qualified_sql_identifier(value, "target_asset")

    @field_validator("slice_predicate")
    @classmethod
    def _validate_slice_predicate(cls, value: str | None) -> str | None:
        return validate_slice_predicate(value)

    @field_validator("expectations")
    @classmethod
    def _validate_expectations(
        cls, value: tuple[ControlTotalExpectation, ...]
    ) -> tuple[ControlTotalExpectation, ...]:
        if not value:
            raise ValueError("ControlTotalsContract must declare at least one expectation")
        seen: set[str] = set()
        for exp in value:
            if exp.expectation_id in seen:
                raise ValueError(
                    f"Duplicate expectation_id {exp.expectation_id!r} in ControlTotalsContract"
                )
            seen.add(exp.expectation_id)
        return value

    def contract_digest(self) -> str:
        """Compute a deterministic SHA-256 digest over this control-totals contract."""
        encoded = canonical_compact_json(self.model_dump(mode="json")).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


class ControlTotalSnapshot(VerificationModel):
    """Deterministic pinned aggregate snapshot supplied by an external ingestion/control tool."""

    spec_version: Literal["1"] = "1"
    contract_id: str
    data_slice: str
    captured_at: datetime
    totals: dict[str, float] = Field(default_factory=dict)
    source_identifier: str | None = None
    snapshot_digest: str | None = None

    @field_validator("contract_id", "data_slice")
    @classmethod
    def _require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Required ControlTotalSnapshot field must not be empty")
        return cleaned

    @field_validator("captured_at")
    @classmethod
    def _validate_utc_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("ControlTotalSnapshot.captured_at must be timezone-aware")
        return value.astimezone(timezone.utc)

    @field_validator("source_identifier")
    @classmethod
    def _normalize_source_identifier(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("totals", mode="before")
    @classmethod
    def _validate_totals(cls, value: Any) -> dict[str, float]:
        if not isinstance(value, dict) or not value:
            raise ValueError("ControlTotalSnapshot.totals must be a non-empty mapping")
        normalized: dict[str, float] = {}
        for raw_key in sorted(value.keys(), key=str):
            key = str(raw_key).strip()
            if not _EXPECTATION_ID_RE.match(key):
                raise ValueError(f"Invalid snapshot total key {raw_key!r}")
            normalized[key] = _validate_finite_float(value[raw_key], f"totals[{key}]")
        return normalized

    @field_validator("snapshot_digest")
    @classmethod
    def _validate_digest_format(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not _SHA256_RE.match(cleaned):
            raise ValueError("snapshot_digest must match 'sha256:<64 hex>'")
        return cleaned

    def compute_snapshot_digest(self) -> str:
        """Compute deterministic SHA-256 digest over snapshot provenance and aggregate totals."""
        payload = self.model_dump(mode="json")
        payload.pop("snapshot_digest", None)
        encoded = canonical_compact_json(payload).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"

    def with_computed_digest(self) -> ControlTotalSnapshot:
        """Return a copy stamped with its exact deterministic snapshot_digest."""
        return self.model_copy(update={"snapshot_digest": self.compute_snapshot_digest()})

    @model_validator(mode="after")
    def _verify_declared_digest(self) -> ControlTotalSnapshot:
        if self.snapshot_digest is not None:
            expected = self.compute_snapshot_digest()
            if self.snapshot_digest != expected:
                raise ValueError(
                    "ControlTotalSnapshot.snapshot_digest does not match canonical payload digest"
                )
        return self


def load_control_totals_contract(path: str | Path) -> ControlTotalsContract:
    """Deterministically load and validate a ControlTotalsContract from YAML or JSON."""
    file_path = Path(path)
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(
            f"Unable to read control-totals contract '{file_path}': {exc}"
        ) from exc

    try:
        if file_path.suffix.casefold() == ".json":
            data = json.loads(raw_text)
        else:
            data = yaml.safe_load(raw_text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ValidationError(
            f"Malformed control-totals contract '{file_path}': {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise ValidationError(
            f"Control-totals contract '{file_path}' must decode to a mapping"
        )
    try:
        return ControlTotalsContract.model_validate(data)
    except PydanticValidationError as exc:
        raise ValidationError(
            f"Invalid control-totals contract '{file_path}': {exc}"
        ) from exc


def load_control_totals_snapshot(path: str | Path) -> ControlTotalSnapshot:
    """Deterministically load and validate a pinned ControlTotalSnapshot from JSON."""
    file_path = Path(path)
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError(
            f"Unable to read control-totals snapshot '{file_path}': {exc}"
        ) from exc

    try:
        snapshot = ControlTotalSnapshot.model_validate_json(raw_text)
    except PydanticValidationError as exc:
        raise ValidationError(
            f"Invalid control-totals snapshot '{file_path}': {exc}"
        ) from exc

    if snapshot.snapshot_digest is None:
        raise ValidationError(
            f"Pinned control-totals snapshot '{file_path}' must include a verified 'snapshot_digest'"
        )
    return snapshot


def _quote_sql_part(part: str, quote_char: str) -> str:
    escaped = part.replace(quote_char, quote_char * 2)
    return f"{quote_char}{escaped}{quote_char}"


def _quote_qualified_asset(asset: str, quote_char: str) -> str:
    validated = validate_qualified_sql_identifier(asset, "asset")
    return ".".join(_quote_sql_part(part, quote_char) for part in validated.split("."))


def _quote_column(column: str, quote_char: str) -> str:
    validated = validate_sql_column_identifier(column, "column")
    return _quote_sql_part(validated, quote_char)


def _combine_predicates(
    base_predicate: str | None,
    override_predicate: str | None,
) -> str:
    parts = [p for p in (base_predicate, override_predicate) if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return f" WHERE {parts[0]}"
    return f" WHERE ({parts[0]}) AND ({parts[1]})"


class _ResolvedMetricQuery:
    __slots__ = (
        "asset",
        "metric_type",
        "column",
        "key_columns",
        "terms",
        "numerator_column",
        "denominator_column",
        "where_clause",
    )

    def __init__(
        self,
        *,
        asset: str,
        metric_type: ControlTotalMetricType,
        column: str | None,
        key_columns: tuple[str, ...],
        terms: tuple[ConservationTerm, ...],
        numerator_column: str | None,
        denominator_column: str | None,
        where_clause: str,
    ) -> None:
        self.asset = asset
        self.metric_type = metric_type
        self.column = column
        self.key_columns = key_columns
        self.terms = terms
        self.numerator_column = numerator_column
        self.denominator_column = denominator_column
        self.where_clause = where_clause


def _resolve_metric_query(
    contract: ControlTotalsContract,
    expectation: ControlTotalExpectation,
    *,
    for_reference: bool,
) -> _ResolvedMetricQuery:
    if for_reference:
        ref = expectation.reference_source
        if ref is None:
            raise ValidationError(
                f"Expectation '{expectation.expectation_id}' has no reference_source"
            )
        return _ResolvedMetricQuery(
            asset=ref.asset,
            metric_type=ref.metric_type or expectation.metric_type,
            column=ref.column or expectation.column,
            key_columns=ref.key_columns or expectation.key_columns,
            terms=ref.terms or expectation.terms,
            numerator_column=ref.numerator_column or expectation.numerator_column,
            denominator_column=ref.denominator_column or expectation.denominator_column,
            where_clause=_combine_predicates(None, ref.slice_predicate),
        )
    return _ResolvedMetricQuery(
        asset=expectation.target_asset or contract.target_asset,
        metric_type=expectation.metric_type,
        column=expectation.column,
        key_columns=expectation.key_columns,
        terms=expectation.terms,
        numerator_column=expectation.numerator_column,
        denominator_column=expectation.denominator_column,
        where_clause=_combine_predicates(
            contract.slice_predicate, expectation.slice_predicate
        ),
    )


def _render_conservation_sum_sql(
    quoted_asset: str,
    where_clause: str,
    terms: tuple[ConservationTerm, ...],
    quote_char: Literal['"', "`"],
) -> str:
    if not terms:
        raise ValidationError("CONSERVATION_SUM requires terms")
    expr_parts = [
        f"({repr(float(term.coefficient))} * COALESCE(CAST({_quote_column(term.column, quote_char)} AS DOUBLE), 0.0))"
        for term in terms
    ]
    count_parts = [
        f"COUNT({_quote_column(term.column, quote_char)})"
        for term in terms
    ]
    sum_expr = " + ".join(expr_parts)
    non_null_guard = " + ".join(count_parts)
    return (
        "SELECT CASE "  # noqa: S608
        f"WHEN ({non_null_guard}) = 0 THEN NULL "
        f"ELSE CAST(SUM({sum_expr}) AS DOUBLE) "
        f"END FROM {quoted_asset}{where_clause}"
    )


def _render_orphan_key_count_sql(
    quoted_asset: str,
    where_clause: str,
    expectation: ControlTotalExpectation,
    key_columns: tuple[str, ...],
    quote_char: Literal['"', "`"],
    *,
    for_reference: bool,
) -> str:
    if for_reference:
        raise ValidationError(
            "ORPHAN_KEY_COUNT cannot be evaluated as a reference_source baseline query"
        )
    if not expectation.reference_asset or not key_columns:
        raise ValidationError("ORPHAN_KEY_COUNT requires key_columns and reference_asset")
    ref_key_cols = expectation.effective_reference_key_columns()
    quoted_ref = _quote_qualified_asset(expectation.reference_asset, quote_char)
    target_select = ", ".join(_quote_column(c, quote_char) for c in key_columns)
    ref_select = ", ".join(_quote_column(c, quote_char) for c in ref_key_cols)
    join_cond = " AND ".join(
        f"_t.{_quote_column(tk, quote_char)} = _r.{_quote_column(rk, quote_char)}"
        for tk, rk in zip(key_columns, ref_key_cols, strict=True)
    )
    first_rk = _quote_column(ref_key_cols[0], quote_char)
    return (
        "SELECT CAST(COUNT(*) AS DOUBLE) "  # noqa: S608
        f"FROM (SELECT {target_select} FROM {quoted_asset}{where_clause}) AS _t "
        f"LEFT JOIN (SELECT DISTINCT {ref_select} FROM {quoted_ref}) AS _r "
        f"ON {join_cond} "
        f"WHERE _r.{first_rk} IS NULL"
    )


def _render_ratio_aggregate_sql(
    quoted_asset: str,
    where_clause: str,
    numerator_column: str | None,
    denominator_column: str | None,
    quote_char: Literal['"', "`"],
) -> str:
    if not numerator_column or not denominator_column:
        raise ValidationError(
            "RATIO_AGGREGATE requires numerator_column and denominator_column"
        )
    q_num = _quote_column(numerator_column, quote_char)
    q_den = _quote_column(denominator_column, quote_char)
    return (
        "SELECT CASE "  # noqa: S608
        f"WHEN SUM(CAST({q_den} AS DOUBLE)) = 0 OR SUM(CAST({q_den} AS DOUBLE)) IS NULL THEN NULL "
        f"ELSE CAST(SUM(CAST({q_num} AS DOUBLE)) / SUM(CAST({q_den} AS DOUBLE)) AS DOUBLE) "
        f"END FROM {quoted_asset}{where_clause}"
    )


def _render_simple_metric_sql(
    spec: _ResolvedMetricQuery,
    quoted_asset: str,
    quote_char: Literal['"', "`"],
) -> str:
    mt = spec.metric_type
    if mt is ControlTotalMetricType.ROW_COUNT:
        return f"SELECT CAST(COUNT(*) AS DOUBLE) FROM {quoted_asset}{spec.where_clause}"  # noqa: S608
    if mt is ControlTotalMetricType.NON_NULL_COUNT:
        if not spec.column:
            raise ValidationError("NON_NULL_COUNT requires a column")
        q_col = _quote_column(spec.column, quote_char)
        return f"SELECT CAST(COUNT({q_col}) AS DOUBLE) FROM {quoted_asset}{spec.where_clause}"  # noqa: S608
    if mt is ControlTotalMetricType.DISTINCT_KEY_COUNT:
        if not spec.key_columns:
            raise ValidationError("DISTINCT_KEY_COUNT requires key_columns")
        q_cols = ", ".join(_quote_column(c, quote_char) for c in spec.key_columns)
        return (
            "SELECT CAST(COUNT(*) AS DOUBLE) "  # noqa: S608
            f"FROM (SELECT DISTINCT {q_cols} FROM {quoted_asset}{spec.where_clause}) AS _distinct_keys"
        )
    if mt is ControlTotalMetricType.SUM_AGGREGATE:
        if not spec.column:
            raise ValidationError("SUM_AGGREGATE requires a column")
        q_col = _quote_column(spec.column, quote_char)
        return (
            f"SELECT CAST(SUM(CAST({q_col} AS DOUBLE)) AS DOUBLE) "  # noqa: S608
            f"FROM {quoted_asset}{spec.where_clause}"
        )
    raise ValidationError(f"Unsupported control-total metric type: {mt!r}")


def build_control_total_select_sql(
    contract: ControlTotalsContract,
    expectation: ControlTotalExpectation,
    *,
    quote_char: Literal['"', "`"] = '"',
    for_reference: bool = False,
) -> str:
    """Render one validated, read-only scalar aggregate SELECT SQL statement.

    Single authority shared by DuckDB (``"``) and Databricks (`` ` ``) adapters.
    """
    spec = _resolve_metric_query(contract, expectation, for_reference=for_reference)
    quoted_asset = _quote_qualified_asset(spec.asset, quote_char)

    if spec.metric_type is ControlTotalMetricType.CONSERVATION_SUM:
        sql = _render_conservation_sum_sql(quoted_asset, spec.where_clause, spec.terms, quote_char)
    elif spec.metric_type is ControlTotalMetricType.ORPHAN_KEY_COUNT:
        sql = _render_orphan_key_count_sql(
            quoted_asset,
            spec.where_clause,
            expectation,
            spec.key_columns,
            quote_char,
            for_reference=for_reference,
        )
    elif spec.metric_type is ControlTotalMetricType.RATIO_AGGREGATE:
        sql = _render_ratio_aggregate_sql(
            quoted_asset,
            spec.where_clause,
            spec.numerator_column,
            spec.denominator_column,
            quote_char,
        )
    else:
        sql = _render_simple_metric_sql(spec, quoted_asset, quote_char)

    return assert_readonly_select_sql(sql)
