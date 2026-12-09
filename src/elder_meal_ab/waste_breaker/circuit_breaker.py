"""Circuit breaker breach evaluation logic and deterministic rollback voucher generation."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from elder_meal_ab.meal_srm_guard.contracts import SrmGuardReport
from elder_meal_ab.waste_breaker.contracts import (
    BreakerEvaluation,
    BreakerPolicy,
    BreakerState,
    RollbackVoucher,
)


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_voucher_id(exp_id: str, config_hash: str, from_version: int, to_version: int) -> str:
    """Create deterministic rollback voucher identifier."""
    digest = hashlib.sha256(f"{exp_id}:{config_hash}:{from_version}:{to_version}".encode("utf-8")).hexdigest()[:8]
    return f"VCH-{exp_id}-{digest}-v{from_version}t{to_version}"


def evaluate_guardrail_breach(
    srm_report: SrmGuardReport,
    policy: BreakerPolicy,
    config_hash: str,
    current_version: int = 1,
    control_variant_id: str = "control_baseline",
    issued_at: str | None = None,
) -> BreakerEvaluation:
    """Evaluate SRM report against plate-waste circuit breaker thresholds and emit voucher on trip."""
    ctrl_detail = srm_report.variants.get(control_variant_id)
    ctrl_waste = ctrl_detail.waste_stats.mean if (ctrl_detail and ctrl_detail.waste_stats.count > 0) else 0.0

    trigger_reasons: list[str] = []
    breached_variants: list[str] = []
    worst_waste = 0.0
    worst_return = 0.0
    warning_only = False

    for vid in sorted(srm_report.variants):
        detail = srm_report.variants[vid]
        w_mean = detail.waste_stats.mean
        worst_waste = max(worst_waste, w_mean)
        worst_return = max(worst_return, detail.return_rate)

        if detail.empty_bucket:
            warning_only = True
            continue

        sample_ready = detail.served_count >= policy.min_sample_size_per_variant
        if not sample_ready:
            if w_mean > policy.max_plate_waste_rate:
                warning_only = True
            continue

        if vid != control_variant_id:
            if w_mean > policy.max_plate_waste_rate:
                breached_variants.append(vid)
                trigger_reasons.append(
                    f"PLATE_WASTE_EXCEEDED:{vid}={w_mean:.4f}>{policy.max_plate_waste_rate:.4f}"
                )
            elif (w_mean - ctrl_waste) > policy.max_waste_delta_over_control and ctrl_detail is not None:
                breached_variants.append(vid)
                trigger_reasons.append(
                    f"WASTE_DELTA_EXCEEDED:{vid}({w_mean:.4f}-ctrl={ctrl_waste:.4f})>{policy.max_waste_delta_over_control:.4f}"
                )
            if detail.return_rate > policy.max_dish_return_rate:
                if vid not in breached_variants:
                    breached_variants.append(vid)
                trigger_reasons.append(
                    f"DISH_RETURN_EXCEEDED:{vid}={detail.return_rate:.4f}>{policy.max_dish_return_rate:.4f}"
                )

    if srm_report.srm_detected and srm_report.total_served >= policy.min_sample_size_per_variant:
        trigger_reasons.append(
            f"SRM_P_VALUE_BREACH:p={srm_report.p_value:.6g}<{policy.min_srm_p_value:.6g}"
        )

    tripped = bool(trigger_reasons)
    if tripped:
        state = BreakerState.TRIPPED
        to_version = current_version + 1
        ts = issued_at or _utc_iso_now()
        voucher = RollbackVoucher(
            voucher_id=build_voucher_id(srm_report.exp_id, config_hash, current_version, to_version),
            exp_id=srm_report.exp_id,
            from_version=current_version,
            to_version=to_version,
            trigger_reason="; ".join(trigger_reasons),
            breached_variants=tuple(sorted(set(breached_variants))),
            waste_rate=round(worst_waste, 6),
            srm_p_value=round(srm_report.p_value, 8),
            fallback_variant=policy.baseline_fallback_variant,
            config_hash=config_hash,
            issued_at=ts,
        )
        active_variant = policy.baseline_fallback_variant
    else:
        state = BreakerState.WARNING if warning_only else BreakerState.CLOSED
        voucher = None
        non_ctrl = [v for v in sorted(srm_report.variants) if v != control_variant_id]
        active_variant = non_ctrl[0] if non_ctrl else policy.baseline_fallback_variant

    return BreakerEvaluation(
        exp_id=srm_report.exp_id,
        state=state,
        tripped=tripped,
        trigger_reasons=tuple(trigger_reasons),
        breached_variants=tuple(sorted(set(breached_variants))),
        worst_waste_rate=round(worst_waste, 6),
        worst_return_rate=round(worst_return, 6),
        srm_p_value=round(srm_report.p_value, 8),
        active_variant_after_guard=active_variant,
        config_hash=config_hash,
        cache_hit=False,
        voucher=voucher,
    )
