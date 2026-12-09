"""Service facade for dish uplift evaluation, temperature calibration, and Helmholtz OOD rejection."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Sequence

from elder_meal_ab.canteen_req_in.contracts import MealIngressVerdict
from elder_meal_ab.meal_ortho_slots.contracts import SlotAllocationVerdict
from elder_meal_ab.meal_uplift_eval.calibrated_uplift import (
    compute_expected_calibration_error,
    compute_helmholtz_free_energy,
    compute_ips_clipped_waste_uplift,
    decimal_reference_softmax,
    quantize_probabilities_unity,
    stable_logsumexp,
    stable_softmax,
)
from elder_meal_ab.meal_uplift_eval.contracts import (
    CalibratedUpliftReport,
    DishCandidateScore,
)


class MealUpliftEvalService:
    """Evaluates dish recommendation logits with shifted Softmax, ECE check, and Helmholtz OOD guard."""

    def __init__(
        self,
        temperature: float = 1.45,
        energy_ood_threshold: float = -1.25,
        min_propensity_clip: float = 0.05,
    ) -> None:
        self.temperature = float(temperature)
        self.energy_ood_threshold = float(energy_ood_threshold)
        self.min_propensity_clip = float(min_propensity_clip)

    def stable_logsumexp(self, logits: Sequence[float]) -> float:
        return stable_logsumexp(logits)

    def stable_softmax(self, logits: Sequence[float], temperature: float | None = None) -> list[float]:
        temp = self.temperature if temperature is None else float(temperature)
        return stable_softmax(logits, temperature=temp)

    def decimal_reference(self, logits: Sequence[float], temperature: float | None = None) -> list[float]:
        temp = self.temperature if temperature is None else float(temperature)
        return decimal_reference_softmax(logits, temperature=temp)

    def evaluate_ece(self, raw_logit_batches: Sequence[Sequence[float]], labels: Sequence[int], temperature: float | None = None) -> dict[str, float]:
        """Compare uncalibrated vs temperature-scaled Expected Calibration Error."""
        temp = self.temperature if temperature is None else float(temperature)
        uncal_conf = [max(stable_softmax(row, 1.0)) for row in raw_logit_batches]
        cal_conf = [max(stable_softmax(row, temp)) for row in raw_logit_batches]
        return {
            "uncalibrated_ece": compute_expected_calibration_error(uncal_conf, labels),
            "calibrated_ece": compute_expected_calibration_error(cal_conf, labels),
        }

    def evaluate_request_uplift(
        self,
        ingress: MealIngressVerdict,
        slot_verdict: SlotAllocationVerdict,
        temperature_override: float | None = None,
    ) -> CalibratedUpliftReport:
        """Evaluate candidate dish logits, enforce Decimal probability unity, and guard Helmholtz OOD."""
        temp = self.temperature if temperature_override is None else float(temperature_override)
        raw_cands = ingress.request.dish_candidates
        if not raw_cands:
            cands = [
                DishCandidateScore(dish_id="dish_clinical_steamed_egg", raw_logit=1.8, propensity=0.5, expected_waste=0.07),
                DishCandidateScore(dish_id="dish_clinical_millet_porridge", raw_logit=1.1, propensity=0.5, expected_waste=0.05),
            ]
        else:
            cands = [
                DishCandidateScore(
                    dish_id=str(item.get("dish_id", f"dish_{idx}")),
                    raw_logit=float(item.get("raw_logit", 0.0)),
                    propensity=float(item.get("propensity", 0.5)),
                    expected_waste=float(item.get("expected_waste", 0.10)),
                )
                for idx, item in enumerate(raw_cands)
            ]

        logits = [c.raw_logit for c in cands]
        dish_ids = [c.dish_id for c in cands]
        lse = stable_logsumexp([z / temp for z in logits])
        probs = stable_softmax(logits, temperature=temp)
        dec_map, dec_sum = quantize_probabilities_unity(dish_ids, probs)
        helmholtz = compute_helmholtz_free_energy(logits, temperature=temp, ood_threshold=self.energy_ood_threshold)

        # Combine dietary ingress OOD with Helmholtz energy OOD
        if ingress.dietary_check.is_ood and not helmholtz.ood_rejected:
            helmholtz = type(helmholtz)(
                free_energy=helmholtz.free_energy,
                threshold=helmholtz.threshold,
                ood_rejected=True,
                reason_code="DIETARY_AND_ENERGY_OOD",
            )

        ips_waste, ips_uplift = compute_ips_clipped_waste_uplift(
            candidates=cands,
            probs=probs,
            min_propensity_clip=self.min_propensity_clip,
        )
        top_idx = max(range(len(probs)), key=lambda i: probs[i])
        return CalibratedUpliftReport(
            request_id=ingress.request.request_id,
            assigned_variant="control_baseline" if helmholtz.ood_rejected else slot_verdict.assigned_variant,
            temperature=temp,
            logsumexp=round(lse, 6),
            probabilities={did: round(p, 8) for did, p in zip(dish_ids, probs)},
            decimal_probabilities=dec_map,
            decimal_sum=dec_sum,
            unity_verified=(dec_sum == Decimal("1.000000")),
            helmholtz_ood=helmholtz,
            ips_expected_waste=ips_waste,
            ips_uplift_score=ips_uplift,
            top_dish_id=None if helmholtz.ood_rejected else dish_ids[top_idx],
        )
