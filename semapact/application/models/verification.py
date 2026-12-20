"""Application result models for independent verification check runs."""

from __future__ import annotations

from dataclasses import dataclass

from semapact.verification import CheckExecutionBatch


@dataclass(frozen=True)
class VerificationReport:
    """One completed tiered verification run plus optional operational persistence IDs."""

    batch: CheckExecutionBatch
    persisted_record_ids: tuple[str, ...] | None = None
