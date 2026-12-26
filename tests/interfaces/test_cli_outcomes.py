"""Unit and contract-level tests for standardized process outcomes and exit codes."""

from __future__ import annotations

import pytest

from semapact.exceptions import (
    GovernanceBlockedError,
    GovernanceReviewRequiredError,
    StorageError,
    ValidationError,
)
from semapact.governance import (
    DecisionResult,
    GovernanceDecision,
    GovernanceGateResult,
    GovernanceOperation,
    PolicyOutcome,
    ValidationOutcome,
    evaluate_governance_gate,
)
from semapact.governance.models import ChangeEvidence
from semapact.interfaces.outcomes import (
    CliExitCode,
    ProcessOutcome,
    exit_code_from_exception,
    exit_code_from_outcome,
    outcome_from_exception,
    outcome_from_gate_result,
    outcome_from_reconciliation_status,
)
from semapact.reconciliation import RuntimeDriftStatus
from semapact.versioning import RequiredBump


def _make_dummy_decision(
    decision: DecisionResult,
    bump: RequiredBump = "none",
    breaking: bool = False,
) -> GovernanceDecision:
    return GovernanceDecision(
        decision_id="test-dec-1",
        decision=decision,
        contract_id="test-contract",
        breaking=breaking,
        required_version_bump=bump,
        validation=ValidationOutcome(valid=True),
        policy=PolicyOutcome(valid=True),
        evidence=ChangeEvidence(has_changes=True),
    )


def test_process_outcome_and_exit_code_mappings():
    """Verify exact 1-to-1 semantic vocabulary to shell exit code mapping."""
    expected_mappings = {
        ProcessOutcome.SUCCESS: CliExitCode.SUCCESS,
        ProcessOutcome.VALIDATION_FAILED: CliExitCode.VALIDATION_FAILED,
        ProcessOutcome.GOVERNANCE_BLOCKED: CliExitCode.GOVERNANCE_BLOCKED,
        ProcessOutcome.REVIEW_REQUIRED: CliExitCode.REVIEW_REQUIRED,
        ProcessOutcome.RUNTIME_ERROR: CliExitCode.RUNTIME_ERROR,
        ProcessOutcome.RUNTIME_DRIFT: CliExitCode.RUNTIME_DRIFT,
        ProcessOutcome.RUNTIME_INDETERMINATE: CliExitCode.RUNTIME_INDETERMINATE,
    }

    for outcome, expected_code in expected_mappings.items():
        assert exit_code_from_outcome(outcome) == expected_code
        assert int(expected_code) in (0, 2, 3, 4, 5, 6, 7)

    assert int(CliExitCode.SUCCESS) == 0
    assert int(CliExitCode.VALIDATION_FAILED) == 2
    assert int(CliExitCode.GOVERNANCE_BLOCKED) == 3
    assert int(CliExitCode.REVIEW_REQUIRED) == 4
    assert int(CliExitCode.RUNTIME_ERROR) == 5
    assert int(CliExitCode.RUNTIME_DRIFT) == 6
    assert int(CliExitCode.RUNTIME_INDETERMINATE) == 7


def test_outcome_from_gate_result():
    """Verify GovernanceGateResult maps directly to the appropriate ProcessOutcome."""
    allowed_res = GovernanceGateResult(
        allowed=True, reason="allowed", decision_id="d1"
    )
    assert outcome_from_gate_result(allowed_res) == ProcessOutcome.SUCCESS

    blocked_res = GovernanceGateResult(
        allowed=False, reason="blocked", decision_id="d2"
    )
    assert outcome_from_gate_result(blocked_res) == ProcessOutcome.GOVERNANCE_BLOCKED

    review_res = GovernanceGateResult(
        allowed=False, reason="review_required", decision_id="d3"
    )
    assert outcome_from_gate_result(review_res) == ProcessOutcome.REVIEW_REQUIRED


def test_outcome_from_reconciliation_status():
    """Runtime assurance outcomes remain distinct from governance outcomes."""
    assert (
        outcome_from_reconciliation_status(RuntimeDriftStatus.IN_SYNC)
        == ProcessOutcome.SUCCESS
    )
    assert (
        outcome_from_reconciliation_status(RuntimeDriftStatus.DRIFT)
        == ProcessOutcome.RUNTIME_DRIFT
    )
    assert (
        outcome_from_reconciliation_status(RuntimeDriftStatus.INDETERMINATE)
        == ProcessOutcome.RUNTIME_INDETERMINATE
    )


def test_outcome_from_exception_and_exit_code():
    """Verify domain, validation, and runtime exceptions map to standardized outcomes and exit codes."""
    blocked_exc = GovernanceBlockedError("Change is blocked")
    assert outcome_from_exception(blocked_exc) == ProcessOutcome.GOVERNANCE_BLOCKED
    assert exit_code_from_exception(blocked_exc) == 3

    review_exc = GovernanceReviewRequiredError("Manual review needed")
    assert outcome_from_exception(review_exc) == ProcessOutcome.REVIEW_REQUIRED
    assert exit_code_from_exception(review_exc) == 4

    val_exc = ValidationError("Invalid ODCS syntax")
    assert outcome_from_exception(val_exc) == ProcessOutcome.VALIDATION_FAILED
    assert exit_code_from_exception(val_exc) == 2

    from semapact.exceptions import ReleaseValidationError

    release_val_exc = ReleaseValidationError("No version bump required")
    assert outcome_from_exception(release_val_exc) == ProcessOutcome.VALIDATION_FAILED
    assert exit_code_from_exception(release_val_exc) == 2

    # Runtime and infrastructure exceptions
    runtime_exc = RuntimeError("Database unreachable")
    assert outcome_from_exception(runtime_exc) == ProcessOutcome.RUNTIME_ERROR
    assert exit_code_from_exception(runtime_exc) == 5

    storage_exc = StorageError("ADLS token expired")
    assert outcome_from_exception(storage_exc) == ProcessOutcome.RUNTIME_ERROR
    assert exit_code_from_exception(storage_exc) == 5

    # SystemExit and KeyboardInterrupt
    assert exit_code_from_exception(KeyboardInterrupt()) == 130
    assert exit_code_from_exception(SystemExit(0)) == 0
    assert exit_code_from_exception(SystemExit(2)) == 2
    assert exit_code_from_exception(SystemExit("string error")) == 5


@pytest.mark.parametrize(
    "operation,decision_result,expected_outcome,expected_exit_code",
    [
        # ANALYZE: Never fails because of governance decision (reports decision transparently)
        (GovernanceOperation.ANALYZE, DecisionResult.ALLOW, ProcessOutcome.SUCCESS, 0),
        (GovernanceOperation.ANALYZE, DecisionResult.REVIEW, ProcessOutcome.SUCCESS, 0),
        (GovernanceOperation.ANALYZE, DecisionResult.BLOCK, ProcessOutcome.SUCCESS, 0),
        # PROPOSE: ALLOW and REVIEW pass; BLOCK is blocked
        (GovernanceOperation.PROPOSE, DecisionResult.ALLOW, ProcessOutcome.SUCCESS, 0),
        (GovernanceOperation.PROPOSE, DecisionResult.REVIEW, ProcessOutcome.SUCCESS, 0),
        (GovernanceOperation.PROPOSE, DecisionResult.BLOCK, ProcessOutcome.GOVERNANCE_BLOCKED, 3),
        # APPLY: ALLOW passes; REVIEW requires review; BLOCK is blocked
        (GovernanceOperation.APPLY, DecisionResult.ALLOW, ProcessOutcome.SUCCESS, 0),
        (GovernanceOperation.APPLY, DecisionResult.REVIEW, ProcessOutcome.REVIEW_REQUIRED, 4),
        (GovernanceOperation.APPLY, DecisionResult.BLOCK, ProcessOutcome.GOVERNANCE_BLOCKED, 3),
        # PUBLISH: Same as APPLY
        (GovernanceOperation.PUBLISH, DecisionResult.ALLOW, ProcessOutcome.SUCCESS, 0),
        (GovernanceOperation.PUBLISH, DecisionResult.REVIEW, ProcessOutcome.REVIEW_REQUIRED, 4),
        (GovernanceOperation.PUBLISH, DecisionResult.BLOCK, ProcessOutcome.GOVERNANCE_BLOCKED, 3),
        # CI: Same as APPLY
        (GovernanceOperation.CI, DecisionResult.ALLOW, ProcessOutcome.SUCCESS, 0),
        (GovernanceOperation.CI, DecisionResult.REVIEW, ProcessOutcome.REVIEW_REQUIRED, 4),
        (GovernanceOperation.CI, DecisionResult.BLOCK, ProcessOutcome.GOVERNANCE_BLOCKED, 3),
    ],
)
def test_governance_gate_to_process_outcome_matrix(
    operation: GovernanceOperation,
    decision_result: DecisionResult,
    expected_outcome: ProcessOutcome,
    expected_exit_code: int,
):
    """Verify that all governance operations and decisions map predictably through the gate."""
    decision = _make_dummy_decision(
        decision_result,
        bump="minor" if decision_result == DecisionResult.REVIEW else ("major" if decision_result == DecisionResult.BLOCK else "none"),
        breaking=(decision_result == DecisionResult.BLOCK),
    )
    gate_res = evaluate_governance_gate(decision, operation)
    outcome = outcome_from_gate_result(gate_res)
    exit_code = exit_code_from_outcome(outcome)

    assert outcome == expected_outcome
    assert int(exit_code) == expected_exit_code


def test_outcome_from_check_batch_exhaustive_failure_class_matrix() -> None:
    """Lock down explicit outcome & exit code mapping for every CheckFailureClass."""
    from datetime import UTC, datetime

    from semapact.interfaces.outcomes import outcome_from_check_batch
    from semapact.verification import (
        CheckExecutionBatch,
        CheckFailureClass,
        CheckInputBinding,
        CheckOutcome,
        CheckTier,
        build_check_result,
    )

    now = datetime(2026, 12, 26, 2, 0, tzinfo=UTC)
    binding = CheckInputBinding(
        contract_id="orders-dp",
        candidate_revision_ref="git:cand-1",
    )

    def _batch(
        overall: CheckOutcome,
        *items: tuple[CheckOutcome, CheckFailureClass],
    ) -> CheckExecutionBatch:
        results = tuple(
            build_check_result(
                check_id=f"check.{idx}",
                tier=CheckTier.L0_STATIC,
                outcome=out,
                failure_class=fc,
                input_bindings=binding,
                summary=f"{out.value}:{fc.value}",
                recorded_at=now,
                duration_ms=1,
            )
            for idx, (out, fc) in enumerate(items)
        )
        return CheckExecutionBatch(
            evaluation_id="eval-matrix",
            input_bindings=binding,
            results=results,
            overall_outcome=overall,
            recorded_at=now,
        )

    # PASS and SKIPPED / INDETERMINATE
    assert outcome_from_check_batch(
        _batch(CheckOutcome.PASS, (CheckOutcome.PASS, CheckFailureClass.NONE))
    ) is ProcessOutcome.SUCCESS
    assert outcome_from_check_batch(
        _batch(CheckOutcome.SKIPPED, (CheckOutcome.SKIPPED, CheckFailureClass.SHORT_CIRCUITED))
    ) is ProcessOutcome.RUNTIME_INDETERMINATE

    concrete_classes = [
        fc
        for fc in CheckFailureClass
        if fc not in {CheckFailureClass.NONE, CheckFailureClass.SHORT_CIRCUITED}
    ]
    assert set(concrete_classes) | {
        CheckFailureClass.NONE,
        CheckFailureClass.SHORT_CIRCUITED,
    } == set(CheckFailureClass)

    expected_block: dict[CheckFailureClass, tuple[ProcessOutcome, CliExitCode]] = {
        CheckFailureClass.GOVERNANCE_POLICY: (
            ProcessOutcome.GOVERNANCE_BLOCKED,
            CliExitCode.GOVERNANCE_BLOCKED,
        ),
        CheckFailureClass.NON_WEAKENING_VIOLATION: (
            ProcessOutcome.GOVERNANCE_BLOCKED,
            CliExitCode.GOVERNANCE_BLOCKED,
        ),
        CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK: (
            ProcessOutcome.GOVERNANCE_BLOCKED,
            CliExitCode.GOVERNANCE_BLOCKED,
        ),
        CheckFailureClass.CONTROL_TOTALS_MISMATCH: (
            ProcessOutcome.GOVERNANCE_BLOCKED,
            CliExitCode.GOVERNANCE_BLOCKED,
        ),
        CheckFailureClass.DATA_QUALITY_FAILURE: (
            ProcessOutcome.GOVERNANCE_BLOCKED,
            CliExitCode.GOVERNANCE_BLOCKED,
        ),
        CheckFailureClass.RUNTIME_SCHEMA_DRIFT: (
            ProcessOutcome.GOVERNANCE_BLOCKED,
            CliExitCode.GOVERNANCE_BLOCKED,
        ),
        CheckFailureClass.SCHEMA_SYNTAX: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.ENVIRONMENT_PRECONDITION: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.EXECUTION_ERROR: (
            ProcessOutcome.RUNTIME_ERROR,
            CliExitCode.RUNTIME_ERROR,
        ),
    }
    assert set(expected_block.keys()) == set(concrete_classes)
    for fc, (exp_out, exp_code) in expected_block.items():
        actual = outcome_from_check_batch(_batch(CheckOutcome.BLOCK, (CheckOutcome.BLOCK, fc)))
        assert actual is exp_out, f"BLOCK/{fc.value} mapped to {actual}, expected {exp_out}"
        assert exit_code_from_outcome(actual) is exp_code

    expected_fail: dict[CheckFailureClass, tuple[ProcessOutcome, CliExitCode]] = {
        CheckFailureClass.RUNTIME_SCHEMA_DRIFT: (
            ProcessOutcome.RUNTIME_DRIFT,
            CliExitCode.RUNTIME_DRIFT,
        ),
        CheckFailureClass.SCHEMA_SYNTAX: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.GOVERNANCE_POLICY: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.NON_WEAKENING_VIOLATION: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.DATA_QUALITY_FAILURE: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.CONTROL_TOTALS_MISMATCH: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.ENVIRONMENT_PRECONDITION: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK: (
            ProcessOutcome.VALIDATION_FAILED,
            CliExitCode.VALIDATION_FAILED,
        ),
        CheckFailureClass.EXECUTION_ERROR: (
            ProcessOutcome.RUNTIME_ERROR,
            CliExitCode.RUNTIME_ERROR,
        ),
    }
    assert set(expected_fail.keys()) == set(concrete_classes)
    for fc, (exp_out, exp_code) in expected_fail.items():
        actual = outcome_from_check_batch(_batch(CheckOutcome.FAIL, (CheckOutcome.FAIL, fc)))
        assert actual is exp_out, f"FAIL/{fc.value} mapped to {actual}, expected {exp_out}"
        assert exit_code_from_outcome(actual) is exp_code

    # INDETERMINATE across every concrete class -> RUNTIME_INDETERMINATE (7)
    for fc in concrete_classes:
        actual = outcome_from_check_batch(
            _batch(CheckOutcome.INDETERMINATE, (CheckOutcome.INDETERMINATE, fc))
        )
        assert actual is ProcessOutcome.RUNTIME_INDETERMINATE
        assert exit_code_from_outcome(actual) is CliExitCode.RUNTIME_INDETERMINATE

    # Multi-result precedence checks
    assert outcome_from_check_batch(
        _batch(
            CheckOutcome.BLOCK,
            (CheckOutcome.BLOCK, CheckFailureClass.SCHEMA_SYNTAX),
            (CheckOutcome.BLOCK, CheckFailureClass.UNSUPPORTED_MANDATORY_CHECK),
        )
    ) is ProcessOutcome.GOVERNANCE_BLOCKED
    assert outcome_from_check_batch(
        _batch(
            CheckOutcome.FAIL,
            (CheckOutcome.FAIL, CheckFailureClass.DATA_QUALITY_FAILURE),
            (CheckOutcome.FAIL, CheckFailureClass.RUNTIME_SCHEMA_DRIFT),
        )
    ) is ProcessOutcome.RUNTIME_DRIFT
