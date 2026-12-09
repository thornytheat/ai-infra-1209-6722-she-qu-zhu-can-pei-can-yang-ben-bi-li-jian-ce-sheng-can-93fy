"""Unit tests for meal_srm_guard Welford variance stability, Chi-square SRM, and empty-bucket safety."""

from __future__ import annotations

import math
import unittest

from elder_meal_ab.meal_srm_guard import (
    MealSrmGuardService,
    SrmValidationError,
    VariantWasteBatch,
)


class TestMealSrmGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = MealSrmGuardService(min_srm_p_value=0.005, variance_eps=1e-9)

    def test_welford_immune_to_large_constant_offset_anti_naive(self) -> None:
        stream = [1e9 + 1.0, 1e9 + 2.0, 1e9 + 3.0, 1e9 + 4.0]
        # Naive textbook formula E[x^2] - E[x]^2 loses all precision in IEEE-754 float64
        naive_mean = sum(stream) / len(stream)
        naive_var = (sum(x * x for x in stream) / len(stream)) - (naive_mean * naive_mean)
        self.assertNotAlmostEqual(naive_var, 1.25, places=2)

        stats = self.svc.summarize_waste_stream(stream)
        self.assertAlmostEqual(stats.sample_variance, 5.0 / 3.0, places=9)
        self.assertAlmostEqual(stats.mean, 1e9 + 2.5, places=6)
        self.assertTrue(math.isfinite(stats.stabilized_std))
        self.assertFalse(stats.zero_variance)

    def test_zero_variance_constant_stream_no_div_by_zero(self) -> None:
        const_stream = [0.15, 0.15, 0.15, 0.15, 0.15]
        stats = self.svc.summarize_waste_stream(const_stream)
        self.assertTrue(stats.zero_variance)
        self.assertEqual(stats.sample_variance, 0.0)
        self.assertAlmostEqual(stats.stabilized_std, math.sqrt(1e-9), places=12)

    def test_balanced_traffic_passes_chi2_srm_check(self) -> None:
        report = self.svc.evaluate_batch(
            exp_id="exp_balanced",
            variants=[
                VariantWasteBatch("control_baseline", 504, 10, (0.10, 0.11, 0.09, 0.10)),
                VariantWasteBatch("treatment_a", 496, 8, (0.08, 0.09, 0.07, 0.08)),
            ],
            expected_ratios={"control_baseline": 0.5, "treatment_a": 0.5},
        )
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.status_code, "OK")
        self.assertGreater(report.p_value, 0.5)

    def test_imbalanced_traffic_triggers_srm_detection(self) -> None:
        report = self.svc.evaluate_batch(
            exp_id="exp_skewed",
            variants=[
                VariantWasteBatch("control_baseline", 120, 3, (0.10, 0.11)),
                VariantWasteBatch("treatment_a", 280, 12, (0.12, 0.13)),
            ],
            expected_ratios={"control_baseline": 0.5, "treatment_a": 0.5},
        )
        self.assertTrue(report.srm_detected)
        self.assertLess(report.p_value, 0.005)
        self.assertEqual(report.status_code, "SRM_IMBALANCE_DETECTED")

    def test_empty_bucket_and_all_zero_waste_handled_without_zero_division(self) -> None:
        report = self.svc.evaluate_batch(
            exp_id="exp_empty",
            variants=[
                VariantWasteBatch("control_baseline", 0, 0, ()),
                VariantWasteBatch("treatment_a", 0, 0, (0.0, 0.0)),
            ],
            expected_ratios={"control_baseline": 0.5, "treatment_a": 0.5},
        )
        self.assertEqual(report.status_code, "EMPTY_TRAFFIC_BUCKET")
        self.assertEqual(report.empty_bucket_count, 2)
        self.assertEqual(report.zero_waste_bucket_count, 2)
        self.assertEqual(report.macro_return_rate, 0.0)
        self.assertEqual(report.micro_return_rate, 0.0)

    def test_all_zero_waste_baseline_status_emitted(self) -> None:
        report = self.svc.evaluate_batch(
            exp_id="exp_zero_waste",
            variants=[
                VariantWasteBatch("control_baseline", 50, 0, (0.0, 0.0, 0.0)),
                VariantWasteBatch("treatment_a", 50, 0, (0.0, 0.0, 0.0)),
            ],
            expected_ratios={"control_baseline": 0.5, "treatment_a": 0.5},
        )
        self.assertEqual(report.status_code, "ZERO_WASTE_BASELINE")
        self.assertEqual(report.zero_waste_bucket_count, 2)

    def test_invalid_expected_ratios_raises_srm_validation_error(self) -> None:
        with self.assertRaises(SrmValidationError):
            self.svc.evaluate_batch(
                exp_id="exp_bad",
                variants=[VariantWasteBatch("control_baseline", 10, 0, (0.1,))],
                expected_ratios={"control_baseline": 0.0},
            )


if __name__ == "__main__":
    unittest.main()
