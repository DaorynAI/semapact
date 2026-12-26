"""TDD tests for standardized independent CheckResult, tiered execution, redaction, and context hygiene."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from semapact.exceptions import ValidationError
from semapact.verification import (
    MAX_FEEDBACK_POINTERS,
    MAX_FEEDBACK_SUMMARY_CHARS,
    MAX_POINTER_HINT_CHARS,
    MAX_POINTER_LOCATION_CHARS,
    MAX_POINTER_RULE_ID_CHARS,
    AgentFeedbackSummary,
    ArtifactDigestBinding,
    CheckExecutionContext,
    CheckFailureClass,
    CheckInputBinding,
    CheckOutcome,
    CheckRegistry,
    CheckResult,
    CheckSpec,
    CheckTier,
    CheckTrustSource,
    FeedbackPointer,
    RawCheckOutcome,
    TieredCheckExecutor,
    build_check_result,
    compute_check_fingerprint,
    redact_payload,
    redact_text,
    serialize_check_result,
)


def _sample_binding(
    *,
    candidate_revision_ref: str = "git:aaaa1111:contracts/orders.yaml",
    data_slice: str | None = "2024-08-01..2024-08-07",
    runtime_run_id: str | None = "run-100",
) -> CheckInputBinding:
    return CheckInputBinding(
        contract_id="orders-dp",
        candidate_revision_ref=candidate_revision_ref,
        base_revision_ref="git:0000aaaa:contracts/orders.yaml",
        companion_artifact_digests=(
            ArtifactDigestBinding(path="sql/views.sql", sha256="sha256:" + "b" * 64),
            ArtifactDigestBinding(path="pipelines/job.yml", sha256="sha256:" + "a" * 64),
        ),
        environment="tst",
        runtime_run_id=runtime_run_id,
        data_slice=data_slice,
        tool_version="datacontract-cli==1.2.12",
    )


def test_check_input_binding_sorts_companion_digests_and_detects_mismatches() -> None:
    b1 = _sample_binding()
    b2 = CheckInputBinding(
        contract_id="orders-dp",
        candidate_revision_ref="git:aaaa1111:contracts/orders.yaml",
        base_revision_ref="git:0000aaaa:contracts/orders.yaml",
        companion_artifact_digests=(
            ArtifactDigestBinding(path="pipelines/job.yml", sha256="sha256:" + "a" * 64),
            ArtifactDigestBinding(path="sql/views.sql", sha256="sha256:" + "b" * 64),
        ),
        environment="tst",
        runtime_run_id="run-100",
        data_slice="2024-08-01..2024-08-07",
        tool_version="datacontract-cli==1.2.12",
    )
    assert [a.path for a in b1.companion_artifact_digests] == ["pipelines/job.yml", "sql/views.sql"]
    assert b1.binding_digest() == b2.binding_digest()
    assert b1.matches(b2)

    changed_rev = _sample_binding(candidate_revision_ref="git:bbbb2222:contracts/orders.yaml")
    changed_slice = _sample_binding(data_slice="2024-08-08..2024-08-14")
    changed_run = _sample_binding(runtime_run_id="run-101")
    assert not b1.matches(changed_rev)
    assert not b1.matches(changed_slice)
    assert not b1.matches(changed_run)
    assert b1.binding_digest() != changed_rev.binding_digest()


def test_check_result_fail_closed_invariants_and_immutability() -> None:
    binding = _sample_binding()
    now = datetime(2026, 12, 20, 1, 0, tzinfo=UTC)

    passed = build_check_result(
        check_id="odcs.lint",
        tier=CheckTier.L0_STATIC,
        outcome=CheckOutcome.PASS,
        failure_class=CheckFailureClass.NONE,
        input_bindings=binding,
        summary="All static lint checks passed.",
        recorded_at=now,
        duration_ms=12,
    )
    assert passed.verifier_authority == "independent"
    assert passed.fingerprint.startswith("sha256:")
    with pytest.raises(PydanticValidationError):
        passed.outcome = CheckOutcome.FAIL  # type: ignore[misc]

    # PASS with non-NONE failure class must fail closed
    with pytest.raises(PydanticValidationError):
        build_check_result(
            check_id="odcs.lint",
            tier=CheckTier.L0_STATIC,
            outcome=CheckOutcome.PASS,
            failure_class=CheckFailureClass.SCHEMA_SYNTAX,
            input_bindings=binding,
            summary="Invalid combo",
            recorded_at=now,
            duration_ms=5,
        )

    # FAIL / BLOCK / INDETERMINATE with NONE or SHORT_CIRCUITED must fail closed
    for bad_outcome in (CheckOutcome.FAIL, CheckOutcome.BLOCK, CheckOutcome.INDETERMINATE):
        for bad_fc in (CheckFailureClass.NONE, CheckFailureClass.SHORT_CIRCUITED):
            with pytest.raises(PydanticValidationError):
                build_check_result(
                    check_id="dq.sql",
                    tier=CheckTier.L2_CLOUD_RUNTIME,
                    outcome=bad_outcome,
                    failure_class=bad_fc,
                    input_bindings=binding,
                    summary="Missing failure class",
                    recorded_at=now,
                    duration_ms=5,
                )

    # Naive timestamp rejected
    with pytest.raises(PydanticValidationError):
        build_check_result(
            check_id="odcs.lint",
            tier=CheckTier.L0_STATIC,
            outcome=CheckOutcome.PASS,
            failure_class=CheckFailureClass.NONE,
            input_bindings=binding,
            summary="Naive time",
            recorded_at=datetime(2026, 12, 20, 1, 0),
            duration_ms=1,
        )

    # Self-certified authority rejected directly on CheckResult
    with pytest.raises(PydanticValidationError):
        CheckResult(
            check_id=passed.check_id,
            tier=passed.tier,
            outcome=passed.outcome,
            failure_class=passed.failure_class,
            fingerprint=passed.fingerprint,
            input_bindings=passed.input_bindings,
            verifier_authority="agent_self_report",  # type: ignore[arg-type]
            evidence={},
            feedback_summary=passed.feedback_summary,
            recorded_at=now,
            duration_ms=1,
        )

    # Direct CheckResult construction with raw sample keys rejected fail-closed
    with pytest.raises(PydanticValidationError):
        CheckResult(
            check_id=passed.check_id,
            tier=passed.tier,
            outcome=passed.outcome,
            failure_class=passed.failure_class,
            fingerprint=passed.fingerprint,
            input_bindings=passed.input_bindings,
            evidence={"failed_samples": [{"ssn": "123-45-6789"}]},
            feedback_summary=passed.feedback_summary,
            recorded_at=now,
            duration_ms=1,
        )


def test_check_fingerprint_is_stable_across_runs_and_sensitive_to_failure_identity() -> None:
    pointers = (
        FeedbackPointer(location="schema[orders].properties[amount]", rule_id="DQ-01", hint="negative value"),
        FeedbackPointer(location="schema[orders].properties[id]", rule_id="PK-01", hint="duplicate key"),
    )
    now1 = datetime(2026, 12, 20, 1, 0, tzinfo=UTC)
    now2 = now1 + timedelta(minutes=15)

    r1 = build_check_result(
        check_id="dq.sql",
        tier=CheckTier.L1_LOCAL_EXEC,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_sample_binding(runtime_run_id="run-1"),
        summary="2 DQ rules failed",
        pointers=pointers,
        recorded_at=now1,
        duration_ms=120,
    )
    r2 = build_check_result(
        check_id="dq.sql",
        tier=CheckTier.L1_LOCAL_EXEC,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_sample_binding(runtime_run_id="run-2"),
        summary="2 DQ rules failed (different prose wording)",
        pointers=tuple(reversed(pointers)),
        recorded_at=now2,
        duration_ms=987,
    )
    assert r1.fingerprint == r2.fingerprint
    assert r1.fingerprint == compute_check_fingerprint(
        check_id="dq.sql",
        tier=CheckTier.L1_LOCAL_EXEC,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        locations=("schema[orders].properties[amount]", "schema[orders].properties[id]"),
        rule_ids=("DQ-01", "PK-01"),
    )

    different_location = build_check_result(
        check_id="dq.sql",
        tier=CheckTier.L1_LOCAL_EXEC,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_sample_binding(),
        summary="Different column failed",
        pointers=(FeedbackPointer(location="schema[orders].properties[status]", rule_id="DQ-02", hint="bad enum"),),
        recorded_at=now1,
        duration_ms=120,
    )
    assert different_location.fingerprint != r1.fingerprint


def test_mandatory_redaction_strips_secrets_samples_tracebacks_and_isolates_caller() -> None:
    raw_evidence: dict[str, Any] = {
        "authorization": "Bearer super_secret_jwt_12345",
        "nested": {
            "api_key": "my_secret_key",
            "url": "https://svc_user:topsecret@dbc-123.cloud.databricks.com/sql/1.0",
            "note": "Auth failed with dapi998877665544 and password=hunter2; next",
            "failed_samples": [{"customer_email": "alice@corp.com", "ssn": "123-45-6789"}],
            "sample_rows": [[1, "bob@corp.com"]],
        },
        "error": (
            "Query failed\n"
            "Traceback (most recent call last):\n"
            '  File "/app/driver.py", line 42, in execute\n'
            "    raise RuntimeError('Bearer tok_secret_999')\n"
            "RuntimeError: Bearer tok_secret_999"
        ),
    }
    snapshot_before = copy.deepcopy(raw_evidence)

    result = build_check_result(
        check_id="dq.databricks",
        tier=CheckTier.L2_CLOUD_RUNTIME,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_sample_binding(),
        summary="Failed connecting to https://svc_user:topsecret@dbc-123.cloud.databricks.com with Bearer tok_abc123",
        pointers=(
            FeedbackPointer(
                location="schema[orders].quality[q1]",
                rule_id="q1",
                hint="Token dapi1122334455 failed\nTraceback (most recent call last):\n  File 'x.py', line 1\nboom",
            ),
        ),
        evidence=raw_evidence,
        recorded_at=datetime(2026, 12, 20, 1, 0, tzinfo=UTC),
        duration_ms=55,
    )

    # Caller dict must not be mutated
    assert raw_evidence == snapshot_before

    serialized = json.dumps(result.model_dump(mode="json"))
    for secret in (
        "super_secret_jwt_12345",
        "my_secret_key",
        "svc_user:topsecret",
        "dapi998877665544",
        "hunter2",
        "alice@corp.com",
        "123-45-6789",
        "bob@corp.com",
        "tok_secret_999",
        "tok_abc123",
        "dapi1122334455",
        "Traceback (most recent call last)",
        'File "/app/driver.py"',
    ):
        assert secret not in serialized, f"Leaked sensitive content: {secret}"

    assert "failed_samples" not in result.evidence["nested"]
    assert "sample_rows" not in result.evidence["nested"]
    assert result.evidence["nested"]["samples_redacted"] is True
    assert result.evidence["authorization"] == "[REDACTED]"
    assert result.evidence["nested"]["api_key"] == "[REDACTED]"

    # Direct helper checks
    assert "ghp_1234567890abcdef" not in redact_text("token ghp_1234567890abcdef")
    assert redact_payload({"password": "abc"}) == {"password": "[REDACTED]"}


def test_feedback_summary_enforces_hard_context_hygiene_bounds() -> None:
    huge_summary = "x" * (MAX_FEEDBACK_SUMMARY_CHARS + 200)
    many_pointers = tuple(
        FeedbackPointer(
            location=f"schema[orders].properties[col_{i}]",
            rule_id=f"R-{i:02d}",
            hint="y" * (MAX_POINTER_HINT_CHARS + 80),
        )
        for i in range(MAX_FEEDBACK_POINTERS + 5)
    )
    result = build_check_result(
        check_id="odcs.lint",
        tier=CheckTier.L0_STATIC,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.SCHEMA_SYNTAX,
        input_bindings=_sample_binding(),
        summary=huge_summary,
        pointers=many_pointers,
        recorded_at=datetime(2026, 12, 20, 1, 0, tzinfo=UTC),
        duration_ms=7,
    )
    fb: AgentFeedbackSummary = result.feedback_summary
    assert len(fb.summary) <= MAX_FEEDBACK_SUMMARY_CHARS
    assert fb.summary.endswith("...")
    assert len(fb.pointers) == MAX_FEEDBACK_POINTERS
    assert fb.truncated_pointer_count == 5
    for ptr in fb.pointers:
        assert len(ptr.hint) <= MAX_POINTER_HINT_CHARS
        assert ptr.hint.endswith("...")


def test_check_registry_fails_closed_on_invalid_duplicate_untrusted_or_empty_plan() -> None:
    registry = CheckRegistry()

    def noop(_ctx: CheckExecutionContext) -> RawCheckOutcome:
        return RawCheckOutcome(outcome=CheckOutcome.PASS, summary="ok")

    # Empty / invalid check_id
    for bad_id in ("", "   ", "INVALID ID", "../escape"):
        with pytest.raises(ValidationError):
            registry.register(
                CheckSpec(
                    check_id=bad_id,
                    tier=CheckTier.L0_STATIC,
                    handler=noop,
                    trust_source=CheckTrustSource.BUILTIN,
                )
            )

    # Untrusted source rejected
    with pytest.raises(ValidationError):
        registry.register(
            CheckSpec(
                check_id="custom.check",
                tier=CheckTier.L0_STATIC,
                handler=noop,
                trust_source="worktree_untrusted",  # type: ignore[arg-type]
            )
        )

    # Non-callable handler rejected
    with pytest.raises(ValidationError):
        registry.register(
            CheckSpec(
                check_id="custom.check",
                tier=CheckTier.L0_STATIC,
                handler="not_callable",  # type: ignore[arg-type]
                trust_source=CheckTrustSource.BUILTIN,
            )
        )

    # Duplicate check_id rejected fail-closed
    spec = CheckSpec(
        check_id="odcs.lint",
        tier=CheckTier.L0_STATIC,
        handler=noop,
        trust_source=CheckTrustSource.BUILTIN,
    )
    registry.register(spec)
    with pytest.raises(ValidationError, match="already registered"):
        registry.register(spec)

    # Explicit empty check_ids or unknown check_id rejected fail-closed
    with pytest.raises(ValidationError):
        registry.resolve_plan([])
    with pytest.raises(ValidationError, match="Unknown check"):
        registry.resolve_plan(["does.not.exist"])

    # Deterministic ordering by (tier, check_id)
    registry.register(
        CheckSpec(
            check_id="cloud.dq",
            tier=CheckTier.L2_CLOUD_RUNTIME,
            handler=noop,
            trust_source=CheckTrustSource.ALLOWLISTED_PROFILE,
        )
    )
    registry.register(
        CheckSpec(
            check_id="a.static",
            tier=CheckTier.L0_STATIC,
            handler=noop,
            trust_source=CheckTrustSource.PINNED_REF,
        )
    )
    registry.register(
        CheckSpec(
            check_id="local.recon",
            tier=CheckTier.L1_LOCAL_EXEC,
            handler=noop,
            trust_source=CheckTrustSource.BUILTIN,
        )
    )
    assert [c.check_id for c in registry.list_checks()] == [
        "a.static",
        "odcs.lint",
        "local.recon",
        "cloud.dq",
    ]


def test_tiered_executor_short_circuits_l1_and_l2_when_l0_fails() -> None:
    registry = CheckRegistry()
    calls: list[str] = []

    def l0_fail(_ctx: CheckExecutionContext) -> RawCheckOutcome:
        calls.append("l0.policy")
        return RawCheckOutcome(
            outcome=CheckOutcome.BLOCK,
            failure_class=CheckFailureClass.NON_WEAKENING_VIOLATION,
            summary="QUALITY_RULE_REMOVED detected",
            pointers=(FeedbackPointer(location="schema[orders].quality[q1]", rule_id="QUALITY_RULE_REMOVED", hint="restore rule"),),
        )

    def l1_check(_ctx: CheckExecutionContext) -> RawCheckOutcome:
        calls.append("l1.duckdb")
        return RawCheckOutcome(outcome=CheckOutcome.PASS, summary="ok")

    def l2_check(_ctx: CheckExecutionContext) -> RawCheckOutcome:
        calls.append("l2.databricks")
        return RawCheckOutcome(outcome=CheckOutcome.PASS, summary="ok")

    registry.register(CheckSpec(check_id="l2.databricks", tier=CheckTier.L2_CLOUD_RUNTIME, handler=l2_check, trust_source=CheckTrustSource.BUILTIN))
    registry.register(CheckSpec(check_id="l1.duckdb", tier=CheckTier.L1_LOCAL_EXEC, handler=l1_check, trust_source=CheckTrustSource.BUILTIN))
    registry.register(CheckSpec(check_id="l0.policy", tier=CheckTier.L0_STATIC, handler=l0_fail, trust_source=CheckTrustSource.BUILTIN))

    fixed_now = datetime(2026, 12, 20, 2, 0, tzinfo=UTC)
    executor = TieredCheckExecutor(registry, clock=lambda: fixed_now)
    batch = executor.execute(input_bindings=_sample_binding(), run_id="run-42")

    # L1 and L2 must NEVER have been invoked
    assert calls == ["l0.policy"]
    assert batch.short_circuited_at_tier == CheckTier.L0_STATIC
    assert batch.overall_outcome == CheckOutcome.BLOCK

    by_id = {r.check_id: r for r in batch.results}
    assert by_id["l0.policy"].outcome == CheckOutcome.BLOCK
    assert by_id["l1.duckdb"].outcome == CheckOutcome.SKIPPED
    assert by_id["l1.duckdb"].failure_class == CheckFailureClass.SHORT_CIRCUITED
    assert by_id["l1.duckdb"].duration_ms == 0
    assert by_id["l1.duckdb"].evidence["short_circuited_by_tier"] == "L0_STATIC"
    assert by_id["l2.databricks"].outcome == CheckOutcome.SKIPPED
    assert by_id["l2.databricks"].failure_class == CheckFailureClass.SHORT_CIRCUITED
    assert by_id["l2.databricks"].duration_ms == 0


def test_tiered_executor_respects_l1_hard_gate_flag_isolation_and_exception_redaction() -> None:
    # Case 1: L1 hard_gate=True failure short-circuits L2
    reg_hard = CheckRegistry()
    calls_hard: list[str] = []

    reg_hard.register(
        CheckSpec(
            check_id="l0.ok",
            tier=CheckTier.L0_STATIC,
            handler=lambda _ctx: RawCheckOutcome(outcome=CheckOutcome.PASS, summary="ok"),
            trust_source=CheckTrustSource.BUILTIN,
        )
    )
    reg_hard.register(
        CheckSpec(
            check_id="l1.gate",
            tier=CheckTier.L1_LOCAL_EXEC,
            handler=lambda _ctx: (
                calls_hard.append("l1.gate"),
                RawCheckOutcome(
                    outcome=CheckOutcome.FAIL,
                    failure_class=CheckFailureClass.CONTROL_TOTALS_MISMATCH,
                    summary="row count mismatch",
                ),
            )[1],
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=True,
        )
    )
    reg_hard.register(
        CheckSpec(
            check_id="l2.cloud",
            tier=CheckTier.L2_CLOUD_RUNTIME,
            handler=lambda _ctx: (
                calls_hard.append("l2.cloud"),
                RawCheckOutcome(outcome=CheckOutcome.PASS, summary="ok"),
            )[1],
            trust_source=CheckTrustSource.BUILTIN,
        )
    )

    batch_hard = TieredCheckExecutor(reg_hard).execute(input_bindings=_sample_binding())
    assert calls_hard == ["l1.gate"]
    assert batch_hard.short_circuited_at_tier == CheckTier.L1_LOCAL_EXEC
    assert batch_hard.results[-1].outcome == CheckOutcome.SKIPPED

    # Case 2: L1 hard_gate=False failure does NOT short-circuit L2; context mutation isolated; exception redacted
    reg_soft = CheckRegistry()
    observed_metadata: list[dict[str, Any]] = []

    def mutating_l1(ctx: CheckExecutionContext) -> RawCheckOutcome:
        ctx.metadata["tampered"] = True
        return RawCheckOutcome(
            outcome=CheckOutcome.FAIL,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            summary="soft warning",
        )

    def exploding_l2(ctx: CheckExecutionContext) -> RawCheckOutcome:
        observed_metadata.append(dict(ctx.metadata))
        raise RuntimeError("Driver crash Bearer dapi_super_secret_token")

    reg_soft.register(
        CheckSpec(
            check_id="l1.soft",
            tier=CheckTier.L1_LOCAL_EXEC,
            handler=mutating_l1,
            trust_source=CheckTrustSource.BUILTIN,
            hard_gate=False,
        )
    )
    reg_soft.register(
        CheckSpec(
            check_id="l2.boom",
            tier=CheckTier.L2_CLOUD_RUNTIME,
            handler=exploding_l2,
            trust_source=CheckTrustSource.BUILTIN,
        )
    )

    caller_metadata = {"env_note": "safe"}
    batch_soft = TieredCheckExecutor(reg_soft).execute(
        input_bindings=_sample_binding(),
        metadata=caller_metadata,
    )
    assert caller_metadata == {"env_note": "safe"}
    assert observed_metadata == [{"env_note": "safe"}]
    assert batch_soft.short_circuited_at_tier is None
    assert batch_soft.overall_outcome == CheckOutcome.INDETERMINATE
    l2_res = batch_soft.results[1]
    assert l2_res.outcome == CheckOutcome.INDETERMINATE
    assert l2_res.failure_class == CheckFailureClass.EXECUTION_ERROR
    assert "dapi_super_secret_token" not in json.dumps(l2_res.model_dump(mode="json"))


def test_executor_catches_invalid_raw_check_outcome_and_short_circuits_higher_tiers() -> None:
    registry = CheckRegistry()
    l2_calls: list[str] = []

    def broken_plugin_l0(_ctx: CheckExecutionContext) -> RawCheckOutcome:
        # Invalid invariant combination (FAIL + NONE) must not crash the whole batch
        return RawCheckOutcome(
            outcome=CheckOutcome.FAIL,
            failure_class=CheckFailureClass.NONE,
            summary="broken plugin forgot failure_class Bearer dapi_leak_123",
        )

    registry.register(
        CheckSpec(
            check_id="l0.broken",
            tier=CheckTier.L0_STATIC,
            handler=broken_plugin_l0,
            trust_source=CheckTrustSource.ALLOWLISTED_PROFILE,
        )
    )
    registry.register(
        CheckSpec(
            check_id="l2.cloud",
            tier=CheckTier.L2_CLOUD_RUNTIME,
            handler=lambda _ctx: (
                l2_calls.append("l2.cloud"),
                RawCheckOutcome(outcome=CheckOutcome.PASS, summary="ok"),
            )[1],
            trust_source=CheckTrustSource.BUILTIN,
        )
    )

    batch = TieredCheckExecutor(registry).execute(input_bindings=_sample_binding())
    assert l2_calls == []
    assert batch.short_circuited_at_tier == CheckTier.L0_STATIC
    assert batch.overall_outcome == CheckOutcome.INDETERMINATE
    l0_res, l2_res = batch.results
    assert l0_res.outcome == CheckOutcome.INDETERMINATE
    assert l0_res.failure_class == CheckFailureClass.EXECUTION_ERROR
    assert "dapi_leak_123" not in json.dumps(l0_res.model_dump(mode="json"))
    assert l2_res.outcome == CheckOutcome.SKIPPED
    assert l2_res.failure_class == CheckFailureClass.SHORT_CIRCUITED


def test_redaction_preserves_telemetry_token_counters_and_redacts_quoted_secrets() -> None:
    telemetry_and_secrets = {
        "token_usage": 1520,
        "token_count": 400,
        "token_budget": 10000,
        "prompt_tokens": 300,
        "completion_tokens": 100,
        "input_tokens": 300,
        "output_tokens": 100,
        "prompt_token": 50,
        "token": "raw_secret_token",
        "auth_token": "auth_secret_val",
        "access_token": "access_secret_val",
        "refresh_token": "refresh_secret_val",
        "api_token": "api_secret_val",
        "bearer_token": "bearer_secret_val",
        "session_token": "session_secret_val",
        "quoted_single": "password='hunter2' secret='top_secret'",
        "quoted_double": 'api_key="my_quoted_secret" token="tok_quoted_999"',
    }
    redacted = redact_payload(telemetry_and_secrets)

    # Telemetry numeric counters must NOT be falsely redacted
    assert redacted["token_usage"] == 1520
    assert redacted["token_count"] == 400
    assert redacted["token_budget"] == 10000
    assert redacted["prompt_tokens"] == 300
    assert redacted["completion_tokens"] == 100
    assert redacted["input_tokens"] == 300
    assert redacted["output_tokens"] == 100
    assert redacted["prompt_token"] == 50

    # Real secret keys MUST be redacted
    for secret_key in (
        "token",
        "auth_token",
        "access_token",
        "refresh_token",
        "api_token",
        "bearer_token",
        "session_token",
    ):
        assert redacted[secret_key] == "[REDACTED]"

    # Quoted inline secrets MUST be redacted
    assert "hunter2" not in redacted["quoted_single"]
    assert "top_secret" not in redacted["quoted_single"]
    assert "my_quoted_secret" not in redacted["quoted_double"]
    assert "tok_quoted_999" not in redacted["quoted_double"]


def test_fingerprint_uses_redacted_pointers_and_bounds_location_and_rule_id() -> None:
    now = datetime(2026, 12, 20, 4, 0, tzinfo=UTC)
    r1 = build_check_result(
        check_id="dq.sql",
        tier=CheckTier.L2_CLOUD_RUNTIME,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_sample_binding(),
        summary="failed",
        pointers=(
            FeedbackPointer(
                location="https://u1:pass1@dbc.example.com/sql?token=dapi11111111",
                rule_id="rule-Bearer tok_aaa111",
                hint="check failed",
            ),
        ),
        recorded_at=now,
        duration_ms=10,
    )
    r2 = build_check_result(
        check_id="dq.sql",
        tier=CheckTier.L2_CLOUD_RUNTIME,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_sample_binding(),
        summary="failed",
        pointers=(
            FeedbackPointer(
                location="https://u2:pass2@dbc.example.com/sql?token=dapi22222222",
                rule_id="rule-Bearer tok_bbb222",
                hint="check failed",
            ),
        ),
        recorded_at=now,
        duration_ms=10,
    )
    assert r1.fingerprint == r2.fingerprint

    # Huge location & rule_id must be deterministically truncated by build_check_result
    # and rejected if constructed unbounded directly on AgentFeedbackSummary
    huge_loc = "schema[orders]." + ("a" * (MAX_POINTER_LOCATION_CHARS + 100))
    huge_rule = "RULE-" + ("r" * (MAX_POINTER_RULE_ID_CHARS + 50))
    bounded = build_check_result(
        check_id="dq.sql",
        tier=CheckTier.L1_LOCAL_EXEC,
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        input_bindings=_sample_binding(),
        summary="huge pointer test",
        pointers=(FeedbackPointer(location=huge_loc, rule_id=huge_rule, hint="fix it"),),
        recorded_at=now,
        duration_ms=5,
    )
    ptr = bounded.feedback_summary.pointers[0]
    assert len(ptr.location) <= MAX_POINTER_LOCATION_CHARS
    assert ptr.location.endswith("...")
    assert ptr.rule_id is not None
    assert len(ptr.rule_id) <= MAX_POINTER_RULE_ID_CHARS
    assert ptr.rule_id.endswith("...")

    with pytest.raises(PydanticValidationError):
        AgentFeedbackSummary(
            check_id="dq.sql",
            outcome=CheckOutcome.FAIL,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            fingerprint=bounded.fingerprint,
            summary="direct unbounded",
            pointers=(FeedbackPointer(location=huge_loc, rule_id=huge_rule, hint="ok"),),
        )


def test_direct_check_result_rejects_unredacted_sensitive_keys_or_secret_patterns() -> None:
    now = datetime(2026, 12, 20, 4, 0, tzinfo=UTC)
    clean = build_check_result(
        check_id="odcs.lint",
        tier=CheckTier.L0_STATIC,
        outcome=CheckOutcome.PASS,
        failure_class=CheckFailureClass.NONE,
        input_bindings=_sample_binding(),
        summary="ok",
        recorded_at=now,
        duration_ms=1,
    )

    # Properly redacted sensitive key is allowed
    redacted_direct = CheckResult(
        check_id=clean.check_id,
        tier=clean.tier,
        outcome=clean.outcome,
        failure_class=clean.failure_class,
        fingerprint=clean.fingerprint,
        input_bindings=clean.input_bindings,
        evidence={"api_key": "[REDACTED]", "token_usage": 42},
        feedback_summary=clean.feedback_summary,
        recorded_at=now,
        duration_ms=1,
    )
    assert redacted_direct.evidence["api_key"] == "[REDACTED]"

    # Unredacted sensitive key or inline secret token must fail closed
    for bad_evidence in (
        {"api_key": "plaintext_secret"},
        {"nested": {"authorization": "Bearer raw_jwt_12345"}},
        {"note": "leaked dapi9988776655"},
        {"url": "https://user:pass@dbc.example.com"},
    ):
        with pytest.raises(PydanticValidationError):
            CheckResult(
                check_id=clean.check_id,
                tier=clean.tier,
                outcome=clean.outcome,
                failure_class=clean.failure_class,
                fingerprint=clean.fingerprint,
                input_bindings=clean.input_bindings,
                evidence=bad_evidence,
                feedback_summary=clean.feedback_summary,
                recorded_at=now,
                duration_ms=1,
            )


def test_direct_agent_feedback_summary_rejects_unredacted_secrets_and_handles_truncation_boundary() -> None:
    now = datetime(2026, 12, 26, 2, 0, tzinfo=UTC)
    fp = "sha256:" + "a" * 64

    # Properly redacted summary and pointers are accepted directly
    clean_fb = AgentFeedbackSummary(
        check_id="dq.datacontract",
        outcome=CheckOutcome.FAIL,
        failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
        fingerprint=fp,
        summary="Failed with Bearer [REDACTED] at https://[REDACTED]@dbc.example.com password=[REDACTED]",
        pointers=(
            FeedbackPointer(
                location="https://[REDACTED]@dbc.example.com/sql",
                rule_id="rule-[REDACTED]",
                hint="Auth failed for [REDACTED] token=[REDACTED]",
            ),
        ),
    )
    assert "[REDACTED]" in clean_fb.summary

    # Unredacted secrets in summary must be rejected on direct construction
    for bad_summary in (
        "Failed with Bearer secret_jwt_token_1234",
        "Databricks PAT dapi998877665544 leaked",
        "Connected to https://svc:hunter2@dbc.example.com/sql",
        "DSN password=super_secret_pw;host=db",
    ):
        with pytest.raises(PydanticValidationError):
            AgentFeedbackSummary(
                check_id="dq.datacontract",
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
                fingerprint=fp,
                summary=bad_summary,
            )

    # Unredacted secrets in pointer location, rule_id, or hint must be rejected
    for bad_ptr in (
        FeedbackPointer(location="https://svc:pw@dbc.example.com/sql", hint="failed"),
        FeedbackPointer(location="schema[orders]", rule_id="Bearer tok_raw_12345", hint="failed"),
        FeedbackPointer(location="schema[orders]", rule_id="R1", hint="leaked dapi1122334455"),
        FeedbackPointer(location="schema[orders]", rule_id="R1", hint="secret=my_raw_secret"),
    ):
        with pytest.raises(PydanticValidationError):
            AgentFeedbackSummary(
                check_id="dq.datacontract",
                outcome=CheckOutcome.FAIL,
                failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
                fingerprint=fp,
                summary="failed cleanly",
                pointers=(bad_ptr,),
            )

    # Redaction + truncation boundary idempotency: secret right at max_chars boundary must not self-reject
    for pad_len in range(MAX_POINTER_HINT_CHARS - 25, MAX_POINTER_HINT_CHARS):
        raw_hint = ("x" * pad_len) + " token=supersecret999"
        res = build_check_result(
            check_id="dq.datacontract",
            tier=CheckTier.L2_CLOUD_RUNTIME,
            outcome=CheckOutcome.FAIL,
            failure_class=CheckFailureClass.DATA_QUALITY_FAILURE,
            input_bindings=_sample_binding(),
            summary=("s" * (MAX_FEEDBACK_SUMMARY_CHARS - 12)) + " password=hunter2",
            pointers=(FeedbackPointer(location="schema[orders]", rule_id="q1", hint=raw_hint),),
            recorded_at=now,
            duration_ms=5,
        )
        raw_json = serialize_check_result(res)
        assert "supersecret999" not in raw_json
        assert "hunter2" not in raw_json
        roundtripped = CheckResult.model_validate_json(raw_json)
        assert roundtripped == res

