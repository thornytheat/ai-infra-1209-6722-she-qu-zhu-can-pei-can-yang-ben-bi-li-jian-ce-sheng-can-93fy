"""Single-pass Welford variance reduction and pure-stdlib Chi-square survival function."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from elder_meal_ab.meal_srm_guard.contracts import (
    SrmGuardReport,
    SrmValidationError,
    VariantSrmDetail,
    VariantWasteBatch,
    WelfordStats,
)


class WelfordAccumulator:
    """Single-pass Welford online mean/M2 variance accumulator immune to large-offset cancellation."""

    def __init__(self, eps: float = 1e-9) -> None:
        if eps <= 0.0:
            raise SrmValidationError("INVALID_VARIANCE_EPS", f"eps must be positive, got {eps}.")
        self.eps = float(eps)
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            raise SrmValidationError("NON_FINITE_WASTE_VALUE", f"Non-finite observation encountered: {value}")
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for item in values:
            self.update(float(item))

    def finalize(self) -> WelfordStats:
        if self.count == 0:
            return WelfordStats(
                count=0,
                mean=0.0,
                m2=0.0,
                sample_variance=0.0,
                stabilized_std=math.sqrt(self.eps),
                zero_variance=True,
                eps=self.eps,
            )
        if self.count == 1:
            return WelfordStats(
                count=1,
                mean=self.mean,
                m2=0.0,
                sample_variance=0.0,
                stabilized_std=math.sqrt(self.eps),
                zero_variance=True,
                eps=self.eps,
            )
        sample_var = max(0.0, self.m2 / (self.count - 1))
        stabilized_std = math.sqrt(sample_var + self.eps)
        zero_var = sample_var <= 1e-15
        return WelfordStats(
            count=self.count,
            mean=self.mean,
            m2=max(0.0, self.m2),
            sample_variance=sample_var,
            stabilized_std=stabilized_std,
            zero_variance=zero_var,
            eps=self.eps,
        )


def _gamma_series_p(a: float, x: float) -> float:
    """Lower incomplete regularized gamma P(a, x) via power series."""
    if x <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(400):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * 1e-14:
            break
    return total * math.exp(-x + a * math.log(x) - gln)


def _gamma_cf_q(a: float, x: float) -> float:
    """Upper incomplete regularized gamma Q(a, x) via Lentz continued fraction."""
    gln = math.lgamma(a)
    b = x + 1.0 - a
    c = 1.0 / 1e-30
    d = 1.0 / (b if abs(b) > 1e-30 else 1e-30)
    h = d
    for i in range(1, 400):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < 1e-30:
            d = 1e-30
        c = b + an / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-14:
            break
    return max(0.0, min(1.0, math.exp(-x + a * math.log(x) - gln) * h))


def chi2_survival_p_value(chi2_stat: float, df: int) -> float:
    """Compute exact right-tail Chi-square p-value Q(df/2, chi2/2) using pure stdlib math."""
    if df <= 0:
        return 1.0
    if chi2_stat <= 0.0:
        return 1.0
    a = df * 0.5
    x = chi2_stat * 0.5
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _gamma_series_p(a, x)))
    return _gamma_cf_q(a, x)


def evaluate_srm_and_waste(
    exp_id: str,
    batches: Sequence[VariantWasteBatch],
    expected_ratios: dict[str, float],
    min_srm_p_value: float = 0.005,
    eps: float = 1e-9,
    control_variant_id: str = "control_baseline",
) -> SrmGuardReport:
    """Evaluate Chi-square SRM and Welford plate-waste variance safely across empty or zero-variance buckets."""
    if not expected_ratios:
        raise SrmValidationError("EMPTY_EXPECTED_RATIOS", "Expected ratio mapping must be non-empty.")

    ratio_sum = sum(float(v) for v in expected_ratios.values())
    if ratio_sum <= 0.0:
        raise SrmValidationError("INVALID_EXPECTED_RATIOS", "Sum of expected ratios must be positive.")
    norm_ratios = {k: float(v) / ratio_sum for k, v in expected_ratios.items() if float(v) >= 0.0}

    batch_map = {b.variant_id: b for b in batches}
    all_variants = sorted(set(norm_ratios) | set(batch_map))
    total_served = sum(max(0, batch_map[v].served_count) for v in all_variants if v in batch_map)

    stats_by_variant: dict[str, WelfordStats] = {}
    for vid in all_variants:
        batch = batch_map.get(vid)
        acc = WelfordAccumulator(eps=eps)
        if batch is not None:
            acc.update_many(batch.waste_observations)
        stats_by_variant[vid] = acc.finalize()

    ctrl_stats = stats_by_variant.get(control_variant_id)

    chi2 = 0.0
    active_ratio_arms = 0
    empty_bucket_count = 0
    zero_waste_bucket_count = 0
    return_rates: list[float] = []
    total_returned = 0
    details: dict[str, VariantSrmDetail] = {}

    for vid in all_variants:
        batch = batch_map.get(vid)
        served = max(0, batch.served_count) if batch is not None else 0
        returned = max(0, batch.returned_count) if batch is not None else 0
        exp_ratio = norm_ratios.get(vid, 0.0)
        exp_count = total_served * exp_ratio
        obs_ratio = (served / total_served) if total_served > 0 else 0.0
        ret_rate = (returned / served) if served > 0 else 0.0
        is_empty = served == 0
        if is_empty:
            empty_bucket_count += 1

        w_stats = stats_by_variant[vid]
        is_zero_waste = (w_stats.count == 0 or (w_stats.mean == 0.0 and w_stats.zero_variance))
        if is_zero_waste:
            zero_waste_bucket_count += 1

        if exp_ratio > 0.0:
            active_ratio_arms += 1
            if exp_count > 0.0:
                chi2 += ((served - exp_count) ** 2) / exp_count

        if ctrl_stats is not None and ctrl_stats.count > 0 and w_stats.count > 0 and vid != control_variant_id:
            pooled_se = math.sqrt(
                (w_stats.sample_variance / max(w_stats.count, 1))
                + (ctrl_stats.sample_variance / max(ctrl_stats.count, 1))
                + eps
            )
            z_vs_ctrl = (w_stats.mean - ctrl_stats.mean) / pooled_se
        else:
            z_vs_ctrl = 0.0

        total_returned += returned
        if served > 0:
            return_rates.append(ret_rate)

        details[vid] = VariantSrmDetail(
            variant_id=vid,
            served_count=served,
            expected_count=round(exp_count, 6),
            expected_ratio=round(exp_ratio, 6),
            observed_ratio=round(obs_ratio, 6),
            returned_count=returned,
            return_rate=round(ret_rate, 6),
            waste_stats=w_stats,
            z_score_vs_control=round(z_vs_ctrl, 6),
            empty_bucket=is_empty,
            zero_waste_baseline=is_zero_waste,
        )

    df = max(0, active_ratio_arms - 1)
    if total_served == 0 or df == 0:
        p_val = 1.0
        srm_detected = False
    else:
        p_val = chi2_survival_p_value(chi2, df)
        srm_detected = p_val < float(min_srm_p_value)

    macro_ret = (sum(return_rates) / len(return_rates)) if return_rates else 0.0
    micro_ret = (total_returned / total_served) if total_served > 0 else 0.0

    if total_served == 0 or empty_bucket_count > 0:
        status_code = "EMPTY_TRAFFIC_BUCKET" if not srm_detected else "SRM_AND_EMPTY_BUCKET"
    elif zero_waste_bucket_count == len(all_variants):
        status_code = "ZERO_WASTE_BASELINE"
    elif srm_detected:
        status_code = "SRM_IMBALANCE_DETECTED"
    else:
        status_code = "OK"

    return SrmGuardReport(
        exp_id=exp_id,
        status_code=status_code,
        total_served=total_served,
        degrees_of_freedom=df,
        chi2_statistic=round(chi2, 6),
        p_value=round(p_val, 8),
        srm_detected=srm_detected,
        empty_bucket_count=empty_bucket_count,
        zero_waste_bucket_count=zero_waste_bucket_count,
        macro_return_rate=round(macro_ret, 6),
        micro_return_rate=round(micro_ret, 6),
        variants=details,
    )
