"""Service facade for evaluating plate-waste guardrails and issuing rollback vouchers."""

from __future__ import annotations

from typing import Any, Sequence

from elder_meal_ab.core.meal_wal_store import StageCacheRegistry, canonical_json_dumps, compute_config_hash
from elder_meal_ab.meal_srm_guard.contracts import SrmGuardReport, VariantWasteBatch
from elder_meal_ab.meal_srm_guard.service import MealSrmGuardService
from elder_meal_ab.waste_breaker.circuit_breaker import evaluate_guardrail_breach
from elder_meal_ab.waste_breaker.contracts import (
    BreakerEvaluation,
    BreakerPolicy,
    BreakerState,
    RollbackVoucher,
)


class WasteBreakerService:
    """Automatic circuit breaker coordinating SRM detection, policy cache invalidation, and failovers."""

    STAGE_NAME = "waste_breaker"

    def __init__(
        self,
        policy: BreakerPolicy | None = None,
        srm_service: MealSrmGuardService | None = None,
        cache_registry: StageCacheRegistry | None = None,
    ) -> None:
        self.policy = policy or BreakerPolicy()
        self.srm_service = srm_service or MealSrmGuardService(min_srm_p_value=self.policy.min_srm_p_value)
        self.cache_registry = cache_registry or StageCacheRegistry()

    def update_policy(self, new_policy: BreakerPolicy) -> str:
        """Update breaker policy and invalidate cached evaluations bound to older config hashes."""
        self.policy = new_policy
        self.srm_service = MealSrmGuardService(min_srm_p_value=new_policy.min_srm_p_value)
        new_hash = self.compute_policy_hash()
        self.invalidate_cache(new_hash)
        return new_hash

    def compute_policy_hash(self) -> str:
        """Return canonical SHA-256 hash of active breaker thresholds."""
        return compute_config_hash(self.policy.to_dict())

    def invalidate_cache(self, active_config_hash: str) -> int:
        """Purge cached breaker decisions whose config_hash no longer matches active_config_hash."""
        return self.cache_registry.invalidate_for_config(self.STAGE_NAME, active_config_hash)

    def evaluate_telemetry(
        self,
        exp_id: str,
        variants: Sequence[VariantWasteBatch | dict[str, Any]],
        expected_ratios: dict[str, float],
        current_version: int = 1,
        active_config_hash: str | None = None,
        control_variant_id: str = "control_baseline",
    ) -> BreakerEvaluation:
        """Run SRM + Welford monitor and evaluate circuit breaker thresholds with config-hash cache."""
        cfg_hash = active_config_hash or self.compute_policy_hash()
        upstream_digest = compute_config_hash(
            {
                "exp_id": exp_id,
                "current_version": current_version,
                "expected_ratios": expected_ratios,
                "variants": [v.to_dict() if isinstance(v, VariantWasteBatch) else v for v in variants],
            }
        )
        cached = self.cache_registry.get(self.STAGE_NAME, cfg_hash, upstream_digest)
        if cached is not None:
            voucher_raw = cached.get("voucher")
            voucher = (
                RollbackVoucher(
                    voucher_id=voucher_raw["voucher_id"],
                    exp_id=voucher_raw["exp_id"],
                    from_version=int(voucher_raw["from_version"]),
                    to_version=int(voucher_raw["to_version"]),
                    trigger_reason=voucher_raw["trigger_reason"],
                    breached_variants=tuple(voucher_raw["breached_variants"]),
                    waste_rate=float(voucher_raw["waste_rate"]),
                    srm_p_value=float(voucher_raw["srm_p_value"]),
                    fallback_variant=voucher_raw["fallback_variant"],
                    config_hash=voucher_raw["config_hash"],
                    issued_at=voucher_raw["issued_at"],
                )
                if voucher_raw
                else None
            )
            return BreakerEvaluation(
                exp_id=cached["exp_id"],
                state=BreakerState(cached["state"]),
                tripped=bool(cached["tripped"]),
                trigger_reasons=tuple(cached["trigger_reasons"]),
                breached_variants=tuple(cached["breached_variants"]),
                worst_waste_rate=float(cached["worst_waste_rate"]),
                worst_return_rate=float(cached["worst_return_rate"]),
                srm_p_value=float(cached["srm_p_value"]),
                active_variant_after_guard=cached["active_variant_after_guard"],
                config_hash=cached["config_hash"],
                cache_hit=True,
                voucher=voucher,
            )

        srm_report: SrmGuardReport = self.srm_service.evaluate_batch(
            exp_id=exp_id,
            variants=variants,
            expected_ratios=expected_ratios,
            control_variant_id=control_variant_id,
        )
        result = evaluate_guardrail_breach(
            srm_report=srm_report,
            policy=self.policy,
            config_hash=cfg_hash,
            current_version=current_version,
            control_variant_id=control_variant_id,
        )
        self.cache_registry.put(self.STAGE_NAME, cfg_hash, upstream_digest, result.to_dict())
        return result

    def describe_upstream_digest(self, payload: dict[str, Any]) -> str:
        return canonical_json_dumps(payload)
