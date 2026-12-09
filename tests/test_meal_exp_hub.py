"""Unit tests for meal_exp_hub optimistic WAL locking, window overlap rejection, and hash propagation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from elder_meal_ab.core import MealWalStore, StageCacheRegistry, StaleVersionConflictError
from elder_meal_ab.meal_exp_hub import (
    EffectiveWindowConflictError,
    ExperimentSpec,
    MealExpHubService,
)
from elder_meal_ab.meal_srm_guard import VariantWasteBatch
from elder_meal_ab.waste_breaker import BreakerPolicy


class TestMealExpHub(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "hub.sqlite3"
        self.store = MealWalStore(self.db_path)
        self.cache = StageCacheRegistry(store=self.store)
        self.hub = MealExpHubService(store=self.store, cache_registry=self.cache)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _spec(
        self,
        exp_id: str = "exp_soft_v1",
        expected_version: int = 0,
        start: str = "2026-12-06T06:00:00Z",
        end: str = "2026-12-06T11:00:00Z",
        traffic_pct: float = 0.8,
    ) -> ExperimentSpec:
        return ExperimentSpec(
            exp_id=exp_id,
            layer_id="texture_adaptation",
            domain_type="orthogonal_layer",
            canteen_id="canteen_changshou_01",
            window_start=start,
            window_end=end,
            traffic_pct=traffic_pct,
            variants=({"variant_id": "control_baseline", "weight": 0.5}, {"variant_id": "soft_arm", "weight": 0.5}),
            expected_version=expected_version,
        )

    def test_wal_mode_enabled_and_optimistic_version_increments(self) -> None:
        self.assertEqual(self.store.get_journal_mode(), "wal")
        pub1 = self.hub.publish_experiment(self._spec(expected_version=0))
        self.assertEqual(pub1.version, 1)
        pub2 = self.hub.publish_experiment(self._spec(expected_version=1, traffic_pct=0.9))
        self.assertEqual(pub2.version, 2)
        self.assertNotEqual(pub1.config_hash, pub2.config_hash)

    def test_stale_version_publish_and_rollback_rejected(self) -> None:
        self.hub.publish_experiment(self._spec(expected_version=0))
        self.hub.publish_experiment(self._spec(expected_version=1, traffic_pct=0.6))

        with self.assertRaises(StaleVersionConflictError) as pub_ctx:
            self.hub.publish_experiment(self._spec(expected_version=1, traffic_pct=0.2))
        self.assertEqual(pub_ctx.exception.code, "STALE_EXP_VERSION")
        self.assertEqual(pub_ctx.exception.actual_version, 2)

        with self.assertRaises(StaleVersionConflictError) as rb_ctx:
            self.hub.rollback_experiment("exp_soft_v1", expected_version=1, reason="stale_operator")
        self.assertEqual(rb_ctx.exception.actual_version, 2)

    def test_overlapping_effective_window_rejected_while_adjacent_allowed(self) -> None:
        self.hub.publish_experiment(
            self._spec(exp_id="exp_morning", start="2026-12-06T06:00:00Z", end="2026-12-06T11:00:00Z")
        )
        # Adjacent [11:00, 14:00) must succeed
        adj = self.hub.publish_experiment(
            self._spec(exp_id="exp_lunch", start="2026-12-06T11:00:00Z", end="2026-12-06T14:00:00Z")
        )
        self.assertEqual(adj.status, "ACTIVE")

        # Overlapping [10:00, 12:00) must raise EffectiveWindowConflictError
        with self.assertRaises(EffectiveWindowConflictError) as ctx:
            self.hub.publish_experiment(
                self._spec(exp_id="exp_overlap", start="2026-12-06T10:00:00Z", end="2026-12-06T12:00:00Z")
            )
        self.assertEqual(ctx.exception.code, "EFFECTIVE_WINDOW_OVERLAP")
        self.assertEqual(len(ctx.exception.conflicts), 2)

    def test_rollback_updates_status_emits_voucher_and_routes_to_baseline(self) -> None:
        self.hub.publish_experiment(
            self._spec(exp_id="exp_rb", start="2026-12-06T06:00:00Z", end="2026-12-06T22:00:00Z", traffic_pct=1.0)
        )
        rb = self.hub.rollback_experiment("exp_rb", expected_version=1, reason="HIGH_WASTE")
        self.assertEqual(rb.status, "ROLLED_BACK")
        self.assertEqual(rb.to_version, 2)
        self.assertEqual(rb.voucher["fallback_variant"], "control_baseline")

        _, verdict = self.hub.route_request(
            {
                "request_id": "req_post_rb",
                "diner_id": "elder_55",
                "canteen_id": "canteen_changshou_01",
                "meal_slot": "lunch",
                "requested_at": "2026-12-06T12:00:00Z",
                "dietary_tag": "standard_balanced",
                "sodium_mg": 500.0,
                "glycemic_load": 18.0,
                "texture_grade": "regular",
            }
        )
        self.assertEqual(verdict.assigned_variant, "control_baseline")

    def test_config_hash_propagation_invalidates_three_downstream_stages(self) -> None:
        pub = self.hub.publish_experiment(
            self._spec(exp_id="exp_prop", start="2026-12-06T06:00:00Z", end="2026-12-06T22:00:00Z")
        )
        # Populate caches in meal_ortho_slots, waste_breaker, and meal_ab_ledger under hash v1
        _, v1 = self.hub.route_request(
            {
                "request_id": "req_cache_1",
                "diner_id": "elder_77",
                "canteen_id": "canteen_changshou_01",
                "meal_slot": "lunch",
                "requested_at": "2026-12-06T12:00:00Z",
                "dietary_tag": "standard_balanced",
                "sodium_mg": 500.0,
                "glycemic_load": 18.0,
                "texture_grade": "regular",
            }
        )
        self.assertFalse(v1.cache_hit)
        self.hub.breaker_service.evaluate_telemetry(
            exp_id="exp_prop",
            variants=[
                VariantWasteBatch("control_baseline", 40, 1, (0.10, 0.11)),
                VariantWasteBatch("soft_arm", 40, 1, (0.11, 0.12)),
            ],
            expected_ratios={"control_baseline": 0.5, "soft_arm": 0.5},
            active_config_hash=pub.config_hash,
        )
        self.cache.put("meal_ab_ledger", pub.config_hash, "limit=100", {"verdict_count": 1})

        # Update breaker policy -> must invalidate all 3 stages
        res = self.hub.update_breaker_policy_and_invalidate(BreakerPolicy(max_plate_waste_rate=0.18))
        self.assertNotEqual(res["config_hash"], pub.config_hash)
        self.assertGreaterEqual(res["invalidated_stages"]["meal_ortho_slots"], 1)
        self.assertGreaterEqual(res["invalidated_stages"]["waste_breaker"], 1)
        self.assertGreaterEqual(res["invalidated_stages"]["meal_ab_ledger"], 1)

    def test_unwritable_db_parent_file_triggers_deterministic_wal_fallback(self) -> None:
        blocker_file = Path(self.tmpdir.name) / "regular_file_blocker"
        blocker_file.write_text("occupied", encoding="utf-8")
        bad_db = blocker_file / "nested.sqlite3"
        fallback_dir = Path(self.tmpdir.name) / "wal_fallback"

        degraded_store = MealWalStore(bad_db, fallback_dir=fallback_dir)
        self.assertIsNotNone(degraded_store.degraded_fallback)
        assert degraded_store.degraded_fallback is not None
        self.assertTrue(degraded_store.degraded_fallback.degraded)
        self.assertEqual(degraded_store.degraded_fallback.error_code, "WAL_DB_PATH_FALLBACK")
        self.assertTrue(degraded_store.active_db_path.is_file())


if __name__ == "__main__":
    unittest.main()
