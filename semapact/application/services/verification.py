"""Thin application orchestration for tiered independent check execution and persistence."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from semapact.application.models.verification import VerificationReport
from semapact.history import (
    OperationalCheckHistoryStore,
    build_operational_check_record,
)
from semapact.verification import (
    CheckInputBinding,
    CheckRegistry,
    TieredCheckExecutor,
)


class VerificationService:
    """Execute registered checks via TieredCheckExecutor and persist to operational history."""

    def __init__(
        self,
        *,
        registry: CheckRegistry,
        history_store: OperationalCheckHistoryStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._executor = TieredCheckExecutor(registry, clock=clock)
        self._history_store = history_store

    def evaluate(
        self,
        *,
        input_bindings: CheckInputBinding,
        check_ids: Sequence[str] | None = None,
        run_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> VerificationReport:
        """Run tiered independent checks and optionally persist redacted records."""
        batch = self._executor.execute(
            input_bindings=input_bindings,
            check_ids=check_ids,
            run_id=run_id,
            metadata=metadata,
        )
        persisted_ids: tuple[str, ...] | None = None
        if self._history_store is not None:
            records = tuple(
                build_operational_check_record(
                    result,
                    evaluation_id=batch.evaluation_id,
                    run_id=batch.run_id,
                )
                for result in batch.results
            )
            self._history_store.record_check_batch(records)
            persisted_ids = tuple(record.record_id for record in records)
        return VerificationReport(
            batch=batch,
            persisted_record_ids=persisted_ids,
        )
