"""Unit tests for waste_breaker automatic tripping, rollback voucher issuance, and config cache invalidation."""

from __future__ import annotations

import unittest

from elder_meal_ab.core import MealWalStore, StageCacheRegistry
from elder_meal_ab.meal_srm_guard import VariantWasteBatch
from elder_meal_ab.waste_breaker import BreakerPolicy, BreakerState, WasteBreakerService


class TestWasteBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MealWalStore(":memory:")
        self.cache = StageCacheRegistry(store=self.store)
        self.policy = BreakerPolicy(
            max_plate_waste_rate=0.22,
            max_waste_delta_over_control=0.05,
            max_dish_return_rate=0.10,
            min_srm_p_value=0.005,
            min_sample_size_per_variant=20,
        )
        self.svc = WasteBreakerService(policy=self.policy, cache_registry=self.cache)

    def test_healthy_telemetry_keeps_breaker_closed(self) -> None:
        ev = self.svc.evaluate_telemetry(
            exp_id="exp_healthy",
            variants=[
                VariantWasteBatch("control_baseline", 100, 2, (0.10, 0.11, 0.09, 0.10)),
                VariantWasteBatch("texture_v2", 98, 2, (0.08, 0.09, 0.07, 0.08)),
            ],
            expected_ratios={"control_baseline": 0.5, "texture_v2": 0.5},
        )
        self.assertEqual(ev.state, BreakerState.CLOSED)
        self.assertFalse(ev.tripped)
        self.assertIsNone(ev.voucher)
        self.assertEqual(ev.active_variant_after_guard, "texture_v2")

    def test_excessive_plate_waste_trips_breaker_and_emits_voucher(self) -> None:
        ev = self.svc.evaluate_telemetry(
            exp_id="exp_waste_spike",
            variants=[
                VariantWasteBatch("control_baseline", 100, 2, (0.10, 0.11, 0.09)),
                VariantWasteBatch("texture_v2", 100, 4, (0.31, 0.33, 0.29)),
            ],
            expected_ratios={"control_baseline": 0.5, "texture_v2": 0.5},
            current_version=3,
        )
        self.assertEqual(ev.state, BreakerState.TRIPPED)
        self.assertTrue(ev.tripped)
        self.assertEqual(ev.active_variant_after_guard, "control_baseline")
        self.assertIsNotNone(ev.voucher)
        assert ev.voucher is not None
        self.assertEqual(ev.voucher.from_version, 3)
        self.assertEqual(ev.voucher.to_version, 4)
        self.assertEqual(ev.voucher.fallback_variant, "control_baseline")
        self.assertIn("texture_v2", ev.breached_variants)

    def test_srm_imbalance_alone_trips_breaker(self) -> None:
        ev = self.svc.evaluate_telemetry(
            exp_id="exp_srm_only",
            variants=[
                VariantWasteBatch("control_baseline", 100, 1, (0.09, 0.10)),
                VariantWasteBatch("texture_v2", 250, 2, (0.09, 0.10)),
            ],
            expected_ratios={"control_baseline": 0.5, "texture_v2": 0.5},
        )
        self.assertTrue(ev.tripped)
        self.assertTrue(any("SRM_P_VALUE_BREACH" in r for r in ev.trigger_reasons))

    def test_dish_return_rate_spike_trips_breaker(self) -> None:
        ev = self.svc.evaluate_telemetry(
            exp_id="exp_return_spike",
            variants=[
                VariantWasteBatch("control_baseline", 100, 2, (0.09, 0.10)),
                VariantWasteBatch("texture_v2", 100, 18, (0.11, 0.12)),
            ],
            expected_ratios={"control_baseline": 0.5, "texture_v2": 0.5},
        )
        self.assertTrue(ev.tripped)
        self.assertTrue(any("DISH_RETURN_EXCEEDED" in r for r in ev.trigger_reasons))

    def test_insufficient_sample_size_or_empty_bucket_enters_warning_not_trip(self) -> None:
        ev = self.svc.evaluate_telemetry(
            exp_id="exp_small_sample",
            variants=[
                VariantWasteBatch("control_baseline", 0, 0, ()),
                VariantWasteBatch("texture_v2", 8, 1, (0.35, 0.30)),
            ],
            expected_ratios={"control_baseline": 0.5, "texture_v2": 0.5},
        )
        self.assertEqual(ev.state, BreakerState.WARNING)
        self.assertFalse(ev.tripped)
        self.assertIsNone(ev.voucher)

    def test_policy_update_invalidates_cached_breaker_evaluation(self) -> None:
        variants = [
            VariantWasteBatch("control_baseline", 80, 1, (0.10, 0.11)),
            VariantWasteBatch("texture_v2", 80, 2, (0.19, 0.20)),
        ]
        ratios = {"control_baseline": 0.5, "texture_v2": 0.5}

        first = self.svc.evaluate_telemetry("exp_cache", variants, ratios)
        self.assertFalse(first.cache_hit)
        self.assertTrue(first.tripped)  # delta 0.09 > 0.05

        second = self.svc.evaluate_telemetry("exp_cache", variants, ratios)
        self.assertTrue(second.cache_hit)

        # Relax delta threshold -> cache must invalidate and recompute as CLOSED
        relaxed = BreakerPolicy(
            max_plate_waste_rate=0.25,
            max_waste_delta_over_control=0.15,
            max_dish_return_rate=0.10,
            min_srm_p_value=0.005,
            min_sample_size_per_variant=20,
        )
        new_hash = self.svc.update_policy(relaxed)
        third = self.svc.evaluate_telemetry("exp_cache", variants, ratios, active_config_hash=new_hash)
        self.assertFalse(third.cache_hit)
        self.assertFalse(third.tripped)
        self.assertEqual(third.state, BreakerState.CLOSED)


if __name__ == "__main__":
    unittest.main()
