"""SQLite persistence for optional operational deployment history."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path

from semapact.history.operational import (
    OperationalCheckRecord,
    OperationalDeploymentEvent,
)
from semapact.utils.deterministic import canonical_compact_json

_CHECK_RESULTS_DDL = """
CREATE TABLE IF NOT EXISTS check_results (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL UNIQUE,
    evaluation_id TEXT NOT NULL,
    run_id TEXT,
    contract_id TEXT NOT NULL,
    check_id TEXT NOT NULL,
    tier TEXT NOT NULL,
    outcome TEXT NOT NULL,
    failure_class TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
)
"""


_CHECK_RESULTS_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_check_results_run_id ON check_results (run_id)",
    "CREATE INDEX IF NOT EXISTS idx_check_results_evaluation_id ON check_results (evaluation_id)",
    "CREATE INDEX IF NOT EXISTS idx_check_results_contract_id ON check_results (contract_id)",
)


def _ensure_check_results_schema(connection: sqlite3.Connection) -> None:
    connection.execute(_CHECK_RESULTS_DDL)
    for index_ddl in _CHECK_RESULTS_INDEXES:
        connection.execute(index_ddl)


class SQLiteOperationalHistorySink:
    """Persist high-frequency operational telemetry without touching Git history."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser().resolve(strict=False)

    def record_deployment(self, event: OperationalDeploymentEvent) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = canonical_compact_json(event.model_dump(mode="json"))
        with sqlite3.connect(self._path) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS deployment_events (
                    event_id TEXT PRIMARY KEY,
                    completed_at TEXT NOT NULL,
                    contract_id TEXT NOT NULL,
                    deployment_plan_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    runtime_target TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            existing = connection.execute(
                "SELECT payload_json FROM deployment_events WHERE event_id = ?",
                (event.event_id,),
            ).fetchone()
            if existing is not None:
                if existing[0] != payload:
                    raise RuntimeError(
                        "Operational deployment event identity already exists "
                        "with different content"
                    )
                return
            connection.execute(
                """
                INSERT INTO deployment_events (
                    event_id,
                    completed_at,
                    contract_id,
                    deployment_plan_id,
                    platform,
                    runtime_target,
                    status,
                    payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.completed_at.isoformat(),
                    event.contract_id,
                    event.deployment_plan_id,
                    event.platform,
                    event.runtime_target,
                    event.status,
                    payload,
                ),
            )

    def record_check_result(self, record: OperationalCheckRecord) -> None:
        self.record_check_batch((record,))

    def record_check_batch(
        self, records: Sequence[OperationalCheckRecord]
    ) -> None:
        if not records:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self._path) as connection:
            _ensure_check_results_schema(connection)
            for record in records:
                payload = canonical_compact_json(record.model_dump(mode="json"))
                existing = connection.execute(
                    "SELECT payload_json FROM check_results WHERE record_id = ?",
                    (record.record_id,),
                ).fetchone()
                if existing is not None:
                    if existing[0] != payload:
                        raise RuntimeError(
                            "Operational check record identity already exists "
                            "with different content"
                        )
                    continue
                res = record.check_result
                connection.execute(
                    """
                    INSERT INTO check_results (
                        record_id,
                        evaluation_id,
                        run_id,
                        contract_id,
                        check_id,
                        tier,
                        outcome,
                        failure_class,
                        fingerprint,
                        recorded_at,
                        payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.record_id,
                        record.evaluation_id,
                        record.run_id,
                        res.input_bindings.contract_id,
                        res.check_id,
                        res.tier.value,
                        res.outcome.value,
                        res.failure_class.value,
                        res.fingerprint,
                        res.recorded_at.isoformat(),
                        payload,
                    ),
                )

    def list_check_results(
        self,
        *,
        run_id: str | None = None,
        evaluation_id: str | None = None,
        contract_id: str | None = None,
        check_id: str | None = None,
    ) -> tuple[OperationalCheckRecord, ...]:
        if not self._path.exists():
            return ()
        clauses: list[str] = []
        params: list[str] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if evaluation_id is not None:
            clauses.append("evaluation_id = ?")
            params.append(evaluation_id)
        if contract_id is not None:
            clauses.append("contract_id = ?")
            params.append(contract_id)
        if check_id is not None:
            clauses.append("check_id = ?")
            params.append(check_id)
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT payload_json FROM check_results{where_sql} ORDER BY seq ASC"  # noqa: S608
        with sqlite3.connect(self._path) as connection:
            _ensure_check_results_schema(connection)
            rows = connection.execute(query, params).fetchall()
        return tuple(
            OperationalCheckRecord.model_validate_json(row[0]) for row in rows
        )
