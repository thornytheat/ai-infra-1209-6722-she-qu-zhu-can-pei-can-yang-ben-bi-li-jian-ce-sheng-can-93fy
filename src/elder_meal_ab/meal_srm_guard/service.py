"""Service facade for Welford variance tracking and Chi-square SRM telemetry monitoring."""

from __future__ import annotations

from typing import Any, Sequence

from elder_meal_ab.meal_srm_guard.contracts import (
    SrmGuardReport,
    VariantWasteBatch,
    WelfordStats,
)
from elder_meal_ab.meal_srm_guard.srm_welford import (
    WelfordAccumulator,
    chi2_survival_p_value,
    evaluate_srm_and_waste,
)


class MealSrmGuardService:
    """Service monitoring plate-waste rate variance and Chi-square bucket balance."""

    def __init__(self, min_srm_p_value: float = 0.005, variance_eps: float = 1e-9) -> None:
        self.min_srm_p_value = float(min_srm_p_value)
        self.variance_eps = float(variance_eps)

    def summarize_waste_stream(self, observations: Sequence[float]) -> WelfordStats:
        """Compute Welford single-pass statistics over a sequence of plate-waste ratios."""
        acc = WelfordAccumulator(eps=self.variance_eps)
        acc.update_many(observations)
        return acc.finalize()

    def compute_srm_p_value(self, chi2_stat: float, df: int) -> float:
        """Expose Chi-square survival function for unit verification."""
        return chi2_survival_p_value(chi2_stat, df)

    def evaluate_batch(
        self,
        exp_id: str,
        variants: Sequence[VariantWasteBatch | dict[str, Any]],
        expected_ratios: dict[str, float],
        control_variant_id: str = "control_baseline",
    ) -> SrmGuardReport:
        """Evaluate SRM Chi-square p-value and Welford stats for a batch of variant telemetry."""
        normalized_batches: list[VariantWasteBatch] = []
        for item in variants:
            if isinstance(item, VariantWasteBatch):
                normalized_batches.append(item)
            else:
                normalized_batches.append(
                    VariantWasteBatch(
                        variant_id=str(item["variant_id"]),
                        served_count=int(item.get("served_count", 0)),
                        returned_count=int(item.get("returned_count", 0)),
                        waste_observations=tuple(float(x) for x in (item.get("waste_observations") or ())),
                    )
                )
        return evaluate_srm_and_waste(
            exp_id=exp_id,
            batches=normalized_batches,
            expected_ratios=expected_ratios,
            min_srm_p_value=self.min_srm_p_value,
            eps=self.variance_eps,
            control_variant_id=control_variant_id,
        )
