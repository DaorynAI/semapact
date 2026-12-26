"""Built-in independent verification check suite registered via CheckRegistry.

Composes authoritative SemaPact primitives across strict cost tiers:
- L0_STATIC: odcs.lint, governance.policy (with Anti-Reward-Hacking guardrails),
  governance.dual_baseline, governance.approval
- L1_LOCAL_EXEC: runtime.readiness, source.recon
- L2_CLOUD_RUNTIME: dq.datacontract, runtime.reconcile
"""

from __future__ import annotations

from collections.abc import Callable

from semapact.application.models.verification import BuiltinCheckInputs
from semapact.application.services._builtin_check_handlers import (
    BuiltinCheckRuntime,
    handle_dq_datacontract,
    handle_governance_approval,
    handle_governance_dual_baseline,
    handle_governance_policy,
    handle_odcs_lint,
    handle_runtime_readiness,
    handle_runtime_reconcile,
    handle_source_recon,
)
from semapact.application.services.governance import GovernanceService
from semapact.core.loader import ContractLoader
from semapact.core.validator import ContractValidator
from semapact.verification import (
    CheckExecutionContext,
    CheckHandler,
    CheckRegistry,
    CheckSpec,
    CheckTier,
    CheckTrustSource,
    RawCheckOutcome,
)

# Deterministic tier-ordered canonical built-in check identifiers.
BUILTIN_CHECK_IDS: tuple[str, ...] = (
    "governance.approval",
    "governance.dual_baseline",
    "governance.policy",
    "odcs.lint",
    "runtime.readiness",
    "source.recon",
    "dq.datacontract",
    "runtime.reconcile",
)

_BuiltinHandlerFn = Callable[[CheckExecutionContext, BuiltinCheckRuntime], RawCheckOutcome]

_BUILTIN_CHECK_DEFINITIONS: tuple[tuple[str, CheckTier, _BuiltinHandlerFn, str], ...] = (
    (
        "odcs.lint",
        CheckTier.L0_STATIC,
        handle_odcs_lint,
        "Validate ODCS 3.x contract syntax, schema, and quality rule completeness.",
    ),
    (
        "governance.policy",
        CheckTier.L0_STATIC,
        handle_governance_policy,
        "Evaluate lifecycle governance policy with Anti-Reward-Hacking non-weakening guardrails.",
    ),
    (
        "governance.dual_baseline",
        CheckTier.L0_STATIC,
        handle_governance_dual_baseline,
        "Evaluate candidate against both protected main and authoritative prior Prod ContractRelease.",
    ),
    (
        "governance.approval",
        CheckTier.L0_STATIC,
        handle_governance_approval,
        "Verify exact PUBLISH ApprovalRecord binding (snapshot ID, bundle digest, and conflict check).",
    ),
    (
        "runtime.readiness",
        CheckTier.L1_LOCAL_EXEC,
        handle_runtime_readiness,
        "Verify runtime environment and storage prerequisites via ReadinessService probes.",
    ),
    (
        "source.recon",
        CheckTier.L1_LOCAL_EXEC,
        handle_source_recon,
        "Reconcile read-only Public Control-Totals aggregates against pinned snapshot or Bronze reference.",
    ),
    (
        "dq.datacontract",
        CheckTier.L2_CLOUD_RUNTIME,
        handle_dq_datacontract,
        "Execute delegated ODCS quality rules via datacontract-cli>=1.2.0 with declared-vs-executed alignment.",
    ),
    (
        "runtime.reconcile",
        CheckTier.L2_CLOUD_RUNTIME,
        handle_runtime_reconcile,
        "Reconcile governed ODCS contract against live runtime schema with trusted system-column exclusions.",
    ),
)


def _bind_handler(
    handler_fn: _BuiltinHandlerFn,
    runtime: BuiltinCheckRuntime,
) -> CheckHandler:
    def _bound(ctx: CheckExecutionContext) -> RawCheckOutcome:
        return handler_fn(ctx, runtime)

    return _bound


def build_builtin_check_registry(
    inputs: BuiltinCheckInputs | None = None,
    *,
    contract_loader: ContractLoader | None = None,
    contract_validator: ContractValidator | None = None,
    governance_service: GovernanceService | None = None,
) -> CheckRegistry:
    """Create a CheckRegistry populated with all trusted BUILTIN checks."""
    runtime = BuiltinCheckRuntime(
        default_inputs=inputs or BuiltinCheckInputs(),
        loader=contract_loader or ContractLoader(),
        validator=contract_validator or ContractValidator(),
        gov_service=governance_service or GovernanceService(),
    )
    registry = CheckRegistry()
    for check_id, tier, handler_fn, description in _BUILTIN_CHECK_DEFINITIONS:
        registry.register(
            CheckSpec(
                check_id=check_id,
                tier=tier,
                handler=_bind_handler(handler_fn, runtime),
                trust_source=CheckTrustSource.BUILTIN,
                hard_gate=True,
                description=description,
            )
        )
    return registry
