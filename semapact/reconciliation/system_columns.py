"""Explicit, narrow, trusted platform-managed system-column exclusion rules.

System-column exclusions are strictly supplied by trusted callers or profiles.
Candidate ODCS contracts must never be consulted to self-exempt runtime columns.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from semapact.lifecycle.identity import normalize_identity_name

_STRICT_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SystemColumnModel(BaseModel):
    """Shared frozen base for system-column exclusion models."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class SystemColumnRule(SystemColumnModel):
    """One narrow, non-wildcard rule declaring a platform-managed system column."""

    column_name: str
    asset_identity: str | None = None
    reason: str | None = None

    @field_validator("column_name")
    @classmethod
    def _validate_column_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not _STRICT_IDENTIFIER_RE.match(cleaned):
            raise ValueError(
                "SystemColumnRule.column_name must be an exact non-wildcard identifier "
                "(pattern '^[A-Za-z_][A-Za-z0-9_]*$')"
            )
        return normalize_identity_name(cleaned, "System column")

    @field_validator("asset_identity")
    @classmethod
    def _validate_asset_identity(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or not _STRICT_IDENTIFIER_RE.match(cleaned):
            raise ValueError(
                "SystemColumnRule.asset_identity must be an exact non-wildcard asset identifier"
            )
        return normalize_identity_name(cleaned, "System column asset")

    @field_validator("reason")
    @classmethod
    def _normalize_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class SystemColumnExclusionPolicy(SystemColumnModel):
    """Trusted allowlist of platform-managed columns excluded from extra-column drift."""

    source: Literal["explicit_caller", "trusted_profile"]
    rules: tuple[SystemColumnRule, ...] = ()

    @field_validator("rules")
    @classmethod
    def _normalize_and_sort_rules(
        cls, value: tuple[SystemColumnRule, ...]
    ) -> tuple[SystemColumnRule, ...]:
        deduped: dict[tuple[str | None, str], SystemColumnRule] = {}
        for rule in value:
            key = (rule.asset_identity, rule.column_name)
            if key not in deduped:
                deduped[key] = rule
        return tuple(
            deduped[k]
            for k in sorted(deduped, key=lambda item: (item[0] or "", item[1]))
        )

    def match(
        self,
        *,
        asset_identity: str,
        property_identity: str,
    ) -> SystemColumnRule | None:
        """Return the narrowest matching trusted rule for an observed-only column."""
        norm_asset = normalize_identity_name(asset_identity, "Observed asset")
        norm_prop = normalize_identity_name(property_identity, "Observed property")
        global_match: SystemColumnRule | None = None
        for rule in self.rules:
            if rule.column_name != norm_prop:
                continue
            if rule.asset_identity == norm_asset:
                return rule
            if rule.asset_identity is None and global_match is None:
                global_match = rule
        return global_match


class ExcludedSystemColumn(SystemColumnModel):
    """Auditable record of one observed-only system column excluded from drift."""

    asset_identity: str
    property_identity: str
    path: str
    reason: str | None = None
