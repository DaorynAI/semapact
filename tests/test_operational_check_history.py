"""TDD tests for Operational History persistence of CheckResults (Three-Store Boundary)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError

from semapact.application.services.verification import VerificationService
from semapact.history import (
    OperationalCheckRecord,
    build_operational_check_record,
    create_operational_check_history_store,
)
from semapact.platforms.sqlite import SQLiteOperationalHistorySink
from semapact.verification import (
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    CheckRegistry,
    CheckSpec,
    CheckTier,
    CheckTrustSource,
    FeedbackPointer,
    RawCheckOutcome,
    build_check_result,
)


def _binding(contract_id: str = "orders-dp") -> CheckInputBinding:
    return CheckInputBinding(
        contract_id=contract_id,
        candidate_revision_ref="git:abcd1234:contracts/orders.yaml",
        environment="tst",
        tool_version="datacontract-cli==1.2.12",
    )


def test_operational_check_record_identity_and_tamper_detection() -> None:
    result = build_check_result(
        check_id="odcs.lint",
        tier=CheckTier.L0_STATIC,
        outcome=CheckOutcome.PASS,
        failure_class=CheckFailureClass.NONE,
        input_bindings=_binding(),
        summary="lint passed",
        recorded_at=datetime(2026, 12, 20, 3, 0, tzinfo=UTC),
        duration_ms=4,
    )
    rec = build_operational_check_record(
        result,
        evaluation_id="eval-1",
        run_id="run-1",
    )
    assert rec.record_id
    with pytest.raises(PydanticValidationError, match="deterministic identity"):
        OperationalCheckRecord(
            record_id="tampered-id",
            evaluation_id=rec.evaluation_id,
            run_id=rec.run_id,
            check_result=rec.check_result,
        )


def test_sqlite_check_history_roundtrip_filtering_idempotency_and_redaction(tmp_path: Path) -> None:
    db_path = tmp_path / "ops" / "semapact_ops.db"
    store = create_operational_check_history_store(f"sqlite:///{db_path}")
    assert isinstance(store, SQLiteOperationalHistorySink)
    assert create_operational_check_history_store(None) is None
    assert create_operational_check_history_store("   ") is None
    with pytest.raises(ValueError, match="Unsupported"):
        create_operational_check_history_store("postgres://localhost/db")

    now = datetime(2026, 12, 20, 3, 5, tzinfo=UTC)
    r1 = build_check_result(
        check_id="odcs.lint",
        tier=CheckTier.L0_STATIC,
        outcome=CheckOutcome.PASS,
        failure_class=CheckFailureClass.NONE,
        input_bindings=_binding("orders-dp"),
        summary="lint ok",
        recorded_at=now,
        duration_ms=8,
    )
    r2 = build_check_result(
        check_id="dq.sql",
        tier=CheckTier.L1_LOCAL_EXEC,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_binding("orders-dp"),
        summary="failed Bearer dapi_secret_token_999",
        pointers=(FeedbackPointer(location="schema[orders].quality[q1]", rule_id="q1", hint="row mismatch"),),
        evidence={"failed_samples": [{"ssn": "999-88-7777"}], "api_key": "secret_xyz"},
        recorded_at=now,
        duration_ms=25,
    )
    rec1 = build_operational_check_record(r1, evaluation_id="eval-A", run_id="run-1")
    rec2 = build_operational_check_record(r2, evaluation_id="eval-A", run_id="run-1")

    store.record_check_batch((rec1, rec2))
    # Idempotent replay of exact same records succeeds without duplicating
    store.record_check_result(rec1)

    loaded = store.list_check_results(run_id="run-1")
    assert loaded == (rec1, rec2)
    assert store.list_check_results(evaluation_id="eval-A", check_id="dq.sql") == (rec2,)
    assert store.list_check_results(contract_id="other-dp") == ()

    # Inspect raw SQLite payload_json and query indexes
    with sqlite3.connect(db_path) as conn:
        raw_rows = conn.execute("SELECT payload_json FROM check_results").fetchall()
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'check_results'"
            ).fetchall()
        }
    assert {
        "idx_check_results_run_id",
        "idx_check_results_evaluation_id",
        "idx_check_results_contract_id",
    }.issubset(indexes)
    assert len(raw_rows) == 2
    combined = "\n".join(row[0] for row in raw_rows)
    assert "dapi_secret_token_999" not in combined
    assert "999-88-7777" not in combined
    assert "secret_xyz" not in combined

    # Tampering with stored payload for same record_id must fail closed on conflict
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE check_results SET payload_json = ? WHERE record_id = ?",
            ('{"corrupted":true}', rec1.record_id),
        )
    with pytest.raises(RuntimeError, match="already exists with different content"):
        store.record_check_result(rec1)


def test_verification_service_persists_to_operational_store_without_touching_git_ledger(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    git_ledger_dir = repo_root / ".semapact" / "history"
    ops_db = tmp_path / "ops_history.sqlite"

    registry = CheckRegistry()
    registry.register(
        CheckSpec(
            check_id="l0.syntax",
            tier=CheckTier.L0_STATIC,
            handler=lambda _ctx: RawCheckOutcome(outcome=CheckOutcome.PASS, summary="valid"),
            trust_source=CheckTrustSource.BUILTIN,
        )
    )
    registry.register(
        CheckSpec(
            check_id="l2.cloud",
            tier=CheckTier.L2_CLOUD_RUNTIME,
            handler=lambda _ctx: RawCheckOutcome(
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.RUNTIME_SCHEMA_DRIFT,
                summary="extra column detected",
                pointers=(FeedbackPointer(location="schema[orders].properties[rogue]", hint="remove or govern"),),
            ),
            trust_source=CheckTrustSource.ALLOWLISTED_PROFILE,
        )
    )

    store = create_operational_check_history_store(f"sqlite:///{ops_db}")
    assert store is not None
    service = VerificationService(registry=registry, history_store=store)
    report = service.evaluate(input_bindings=_binding(), run_id="run-99")

    assert report.persisted_record_ids is not None
    assert len(report.persisted_record_ids) == 2
    assert report.batch.overall_outcome == CheckOutcome.FAIL

    replayed = store.list_check_results(run_id="run-99")
    assert len(replayed) == 2
    assert [r.check_result for r in replayed] == list(report.batch.results)

    # Three-Store Boundary: Git governance ledger directory must remain completely untouched
    assert not git_ledger_dir.exists()


def test_sqlite_roundtrip_accepts_redacted_feedback_at_truncation_boundaries(
    tmp_path: Path,
) -> None:
    """build_check_result() redacted feedback must survive SQLite JSON round-trip cleanly."""
    from semapact.verification import MAX_FEEDBACK_SUMMARY_CHARS, MAX_POINTER_HINT_CHARS

    db_path = tmp_path / "ops_redacted_roundtrip.sqlite"
    store = create_operational_check_history_store(f"sqlite:///{db_path}")
    assert store is not None

    now = datetime(2026, 12, 26, 2, 15, tzinfo=UTC)
    result = build_check_result(
        check_id="dq.datacontract",
        tier=CheckTier.L2_CLOUD_RUNTIME,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_binding("orders-dp"),
        summary=("z" * (MAX_FEEDBACK_SUMMARY_CHARS - 10)) + " Bearer tok_live_998877",
        pointers=(
            FeedbackPointer(
                location="https://svc:topsecret@dbc.example.com/sql?token=dapi12345678",
                rule_id="rule-Bearer tok_rule_999",
                hint=("h" * (MAX_POINTER_HINT_CHARS - 12)) + " password=supersecret",
            ),
        ),
        recorded_at=now,
        duration_ms=12,
    )
    rec = build_operational_check_record(result, evaluation_id="eval-rt", run_id="run-rt")
    store.record_check_result(rec)

    loaded = store.list_check_results(run_id="run-rt")
    assert loaded == (rec,)

    with sqlite3.connect(db_path) as conn:
        raw_payload = conn.execute(
            "SELECT payload_json FROM check_results WHERE record_id = ?",
            (rec.record_id,),
        ).fetchone()[0]
    for secret in ("tok_live_998877", "topsecret", "dapi12345678", "tok_rule_999", "supersecret"):
        assert secret not in raw_payload
