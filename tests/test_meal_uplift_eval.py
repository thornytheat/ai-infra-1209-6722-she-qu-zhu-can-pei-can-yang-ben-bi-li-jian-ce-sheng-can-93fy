"""Unit tests for meal_uplift_eval shifted LogSumExp/Softmax, Decimal unity, ECE, and Helmholtz OOD."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from elder_meal_ab.canteen_req_in import CanteenIngressService
from elder_meal_ab.meal_ortho_slots.contracts import SlotAllocationVerdict
from elder_meal_ab.meal_uplift_eval import MealUpliftEvalService, UpliftEvalError


class TestMealUpliftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = MealUpliftEvalService(temperature=1.8, energy_ood_threshold=-1.25, min_propensity_clip=0.05)

    def _make_slot_verdict(self, request_id: str = "req_u1", variant: str = "texture_boost_v2") -> SlotAllocationVerdict:
        return SlotAllocationVerdict(
            verdict_id="VRD-test",
            request_id=request_id,
            diner_hash="hash123",
            canteen_id="canteen_changshou_01",
            meal_slot="lunch",
            winning_rule_id="r_test",
            winning_domain_type="orthogonal_layer",
            winning_priority=200,
            exp_id="exp_soft",
            layer_id="texture_adaptation",
            bucket_id=120,
            assigned_variant=variant,
            config_hash="cfg_abc",
            cache_hit=False,
            conflict_records=(),
            quota_allocations={"control_baseline": 500, variant: 500},
        )

    def test_extreme_logits_shifted_softmax_vs_decimal_and_anti_naive(self) -> None:
        extreme_logits = [800.0, -800.0, 798.5]
        # Naive exp(800) overflows IEEE-754 float64
        with self.assertRaises(OverflowError):
            _ = [math.exp(x) for x in extreme_logits]

        for candidate in ([500.0, -500.0, 498.5], extreme_logits):
            probs = self.svc.stable_softmax(candidate, temperature=1.0)
            ref = self.svc.decimal_reference(candidate, temperature=1.0)
            for p, r in zip(probs, ref):
                self.assertTrue(math.isfinite(p))
                self.assertLess(abs(p - r), 1e-6)

        underflow_logits = [-800.0, -799.0, -802.0]
        u_probs = self.svc.stable_softmax(underflow_logits, temperature=1.0)
        u_ref = self.svc.decimal_reference(underflow_logits, temperature=1.0)
        for p, r in zip(u_probs, u_ref):
            self.assertLess(abs(p - r), 1e-6)

    def test_decimal_probability_unity_exact_conservation(self) -> None:
        ingress = CanteenIngressService().process_request(
            {
                "request_id": "req_unity",
                "diner_id": "elder_201",
                "canteen_id": "canteen_changshou_01",
                "meal_slot": "lunch",
                "requested_at": "2026-12-06T12:00:00Z",
                "dietary_tag": "standard_balanced",
                "sodium_mg": 550.0,
                "glycemic_load": 20.0,
                "texture_grade": "regular",
                "dish_candidates": [
                    {"dish_id": "dish_a", "raw_logit": 1.333, "propensity": 0.4, "expected_waste": 0.08},
                    {"dish_id": "dish_b", "raw_logit": 1.333, "propensity": 0.3, "expected_waste": 0.11},
                    {"dish_id": "dish_c", "raw_logit": 1.333, "propensity": 0.3, "expected_waste": 0.12},
                ],
            }
        )
        report = self.svc.evaluate_request_uplift(ingress, self._make_slot_verdict("req_unity"))
        self.assertTrue(report.unity_verified)
        self.assertEqual(report.decimal_sum, Decimal("1.000000"))

    def test_temperature_scaling_reduces_expected_calibration_error(self) -> None:
        # Over-confident raw logits whose true empirical accuracy is ~0.67
        batches = [
            [4.0, 0.0],
            [4.0, 0.0],
            [4.0, 0.0],
            [3.5, 0.0],
            [3.5, 0.0],
            [3.5, 0.0],
        ]
        labels = [1, 1, 0, 1, 1, 0]
        ece_res = self.svc.evaluate_ece(batches, labels, temperature=4.5)
        self.assertLess(ece_res["calibrated_ece"], ece_res["uncalibrated_ece"])

    def test_helmholtz_energy_rejects_ood_dish_scores_and_routes_to_control(self) -> None:
        ingress = CanteenIngressService().process_request(
            {
                "request_id": "req_helm_ood",
                "diner_id": "elder_202",
                "canteen_id": "canteen_changshou_01",
                "meal_slot": "lunch",
                "requested_at": "2026-12-06T12:00:00Z",
                "dietary_tag": "standard_balanced",
                "sodium_mg": 500.0,
                "glycemic_load": 18.0,
                "texture_grade": "regular",
                "dish_candidates": [
                    {"dish_id": "dish_weird_1", "raw_logit": -2.8, "propensity": 0.5, "expected_waste": 0.4},
                    {"dish_id": "dish_weird_2", "raw_logit": -3.1, "propensity": 0.5, "expected_waste": 0.5},
                ],
            }
        )
        report = self.svc.evaluate_request_uplift(ingress, self._make_slot_verdict("req_helm_ood"))
        self.assertTrue(report.helmholtz_ood.ood_rejected)
        self.assertEqual(report.helmholtz_ood.reason_code, "HELMHOLTZ_ENERGY_OOD")
        self.assertEqual(report.assigned_variant, "control_baseline")
        self.assertIsNone(report.top_dish_id)

    def test_ips_propensity_clipping_bounds_rare_exposure_variance(self) -> None:
        ingress = CanteenIngressService().process_request(
            {
                "request_id": "req_ips",
                "diner_id": "elder_203",
                "canteen_id": "canteen_changshou_01",
                "meal_slot": "lunch",
                "requested_at": "2026-12-06T12:00:00Z",
                "dietary_tag": "standard_balanced",
                "sodium_mg": 500.0,
                "glycemic_load": 18.0,
                "texture_grade": "regular",
                "dish_candidates": [
                    {"dish_id": "dish_rare", "raw_logit": 2.5, "propensity": 1e-8, "expected_waste": 0.04},
                    {"dish_id": "dish_common", "raw_logit": 1.0, "propensity": 0.8, "expected_waste": 0.14},
                ],
            }
        )
        report = self.svc.evaluate_request_uplift(ingress, self._make_slot_verdict("req_ips"))
        self.assertFalse(report.helmholtz_ood.ood_rejected)
        self.assertTrue(math.isfinite(report.ips_expected_waste))
        self.assertGreater(report.ips_uplift_score, 0.0)

    def test_non_finite_logit_or_non_positive_temperature_raises(self) -> None:
        with self.assertRaises(UpliftEvalError):
            self.svc.stable_logsumexp([1.0, float("nan")])
        with self.assertRaises(UpliftEvalError):
            self.svc.stable_softmax([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
