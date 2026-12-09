"""Unit tests for meal_ortho_slots priority arbitration, Tarjan cycle detection, and quota conservation."""

from __future__ import annotations

import random
import unittest

from elder_meal_ab.canteen_req_in import CanteenIngressService
from elder_meal_ab.core import MealWalStore, StageCacheRegistry
from elder_meal_ab.meal_ortho_slots import (
    LayerCycleError,
    LayerTopologyNode,
    OrthoLayerRule,
    OrthoSlotService,
)
from elder_meal_ab.meal_ortho_slots.contracts import VariantWeightSpec


class TestMealOrthoSlots(unittest.TestCase):
    def setUp(self) -> None:
        self.ingress = CanteenIngressService().process_request(
            {
                "request_id": "req_slot_01",
                "diner_id": "elder_1001",
                "canteen_id": "canteen_changshou_01",
                "meal_slot": "lunch",
                "requested_at": "2026-12-06T11:30:00Z",
                "dietary_tag": "soft_low_sodium",
                "sodium_mg": 380.0,
                "glycemic_load": 16.0,
                "texture_grade": "soft",
            }
        )
        self.store = MealWalStore(":memory:")
        self.cache = StageCacheRegistry(store=self.store)
        self.svc = OrthoSlotService(cache_registry=self.cache, bucket_total=1000)

    def test_priority_arbitration_order_independent_and_logs_conflicts(self) -> None:
        rules = [
            OrthoLayerRule(
                rule_id="r_base",
                exp_id="exp_base",
                layer_id="texture_adaptation",
                domain_type="baseline",
                canteen_id="*",
                variants=(VariantWeightSpec("control_baseline", 1.0),),
            ),
            OrthoLayerRule(
                rule_id="r_ortho",
                exp_id="exp_ortho",
                layer_id="texture_adaptation",
                domain_type="orthogonal_layer",
                canteen_id="canteen_changshou_01",
                variants=(VariantWeightSpec("control_baseline", 0.5), VariantWeightSpec("soft_v2", 0.5)),
            ),
            OrthoLayerRule(
                rule_id="r_excl",
                exp_id="exp_excl",
                layer_id="canteen_exclusive_pilot",
                domain_type="exclusive_canteen",
                canteen_id="canteen_changshou_01",
                variants=(VariantWeightSpec("pilot_a", 1.0),),
            ),
            OrthoLayerRule(
                rule_id="r_clin",
                exp_id="exp_clin",
                layer_id="low_sodium_clinical_hold",
                domain_type="clinical_diet_hold",
                canteen_id="canteen_changshou_01",
                variants=(VariantWeightSpec("clinical_safe_menu", 1.0),),
            ),
        ]

        baseline_verdict = self.svc.allocate_slot(self.ingress, rules)
        self.assertEqual(baseline_verdict.winning_rule_id, "r_clin")
        self.assertEqual(baseline_verdict.winning_priority, 400)
        self.assertEqual(len(baseline_verdict.conflict_records), 3)

        rng = random.Random(42)
        for _ in range(5):
            shuffled = list(rules)
            rng.shuffle(shuffled)
            verdict = self.svc.allocate_slot(self.ingress, shuffled)
            self.assertEqual(verdict.winning_rule_id, "r_clin")
            self.assertEqual(verdict.assigned_variant, baseline_verdict.assigned_variant)
            self.assertEqual(
                [c.shadowed_rule_id for c in verdict.conflict_records],
                ["r_excl", "r_ortho", "r_base"],
            )

    def test_tarjan_detects_multi_node_cycle_and_self_loop(self) -> None:
        cyclic_nodes = [
            LayerTopologyNode("layer_a", "s1", "orthogonal_layer", depends_on=("layer_b",)),
            LayerTopologyNode("layer_b", "s2", "orthogonal_layer", depends_on=("layer_c",)),
            LayerTopologyNode("layer_c", "s3", "orthogonal_layer", depends_on=("layer_a",)),
        ]
        with self.assertRaises(LayerCycleError) as ctx:
            self.svc.validate_topology(cyclic_nodes)
        self.assertEqual(ctx.exception.code, "ORTHO_LAYER_CYCLE")
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

        self_loop = [LayerTopologyNode("layer_self", "s1", "orthogonal_layer", depends_on=("layer_self",))]
        with self.assertRaises(LayerCycleError):
            self.svc.validate_topology(self_loop)

    def test_tarjan_accepts_valid_dag_topology(self) -> None:
        dag = [
            LayerTopologyNode("texture_adaptation", "s1", "orthogonal_layer", depends_on=()),
            LayerTopologyNode("portion_nutrition_rank", "s2", "orthogonal_layer", depends_on=("texture_adaptation",)),
            LayerTopologyNode("low_sodium_clinical_hold", "s3", "clinical_diet_hold", depends_on=()),
        ]
        order = self.svc.validate_topology(dag)
        self.assertEqual(set(order), {"texture_adaptation", "portion_nutrition_rank", "low_sodium_clinical_hold"})

    def test_largest_remainder_quota_conserves_exact_bucket_total(self) -> None:
        rule = OrthoLayerRule(
            rule_id="r_three_way",
            exp_id="exp_three_way",
            layer_id="texture_adaptation",
            domain_type="orthogonal_layer",
            canteen_id="*",
            traffic_pct=0.77,
            variants=(
                VariantWeightSpec("control_baseline", 1.0),
                VariantWeightSpec("arm_a", 1.0),
                VariantWeightSpec("arm_b", 1.0),
            ),
        )
        verdict = self.svc.allocate_slot(self.ingress, [rule])
        self.assertEqual(sum(verdict.quota_allocations.values()), 1000)

    def test_config_hash_change_invalidates_cached_slot_allocation(self) -> None:
        rule_v1 = [
            OrthoLayerRule(
                rule_id="r_1",
                exp_id="exp_1",
                layer_id="texture_adaptation",
                domain_type="orthogonal_layer",
                canteen_id="*",
                variants=(VariantWeightSpec("control_baseline", 0.5), VariantWeightSpec("arm_a", 0.5)),
            )
        ]
        v1 = self.svc.allocate_slot(self.ingress, rule_v1)
        self.assertFalse(v1.cache_hit)
        v1_cached = self.svc.allocate_slot(self.ingress, rule_v1)
        self.assertTrue(v1_cached.cache_hit)

        rule_v2 = [
            OrthoLayerRule(
                rule_id="r_1",
                exp_id="exp_1",
                layer_id="texture_adaptation",
                domain_type="orthogonal_layer",
                canteen_id="*",
                variants=(VariantWeightSpec("control_baseline", 0.2), VariantWeightSpec("arm_a", 0.8)),
            )
        ]
        hash_v2 = self.svc.compute_rule_config_hash(rule_v2)
        removed = self.svc.invalidate_cache(hash_v2)
        self.assertGreaterEqual(removed, 1)
        v2 = self.svc.allocate_slot(self.ingress, rule_v2, active_config_hash=hash_v2)
        self.assertFalse(v2.cache_hit)
        self.assertEqual(v2.quota_allocations["arm_a"], 800)

    def test_ood_dietary_ingress_forces_safe_fallback_variant(self) -> None:
        ood_ingress = CanteenIngressService().process_request(
            {
                "request_id": "req_ood_01",
                "diner_id": "elder_9001",
                "canteen_id": "canteen_changshou_01",
                "meal_slot": "dinner",
                "requested_at": "2026-12-06T17:30:00Z",
                "dietary_tag": "dysphagia_puree",
                "sodium_mg": 1400.0,
                "glycemic_load": 35.0,
                "texture_grade": "regular",
            }
        )
        rules = [
            OrthoLayerRule(
                rule_id="r_explore",
                exp_id="exp_explore",
                layer_id="texture_adaptation",
                domain_type="orthogonal_layer",
                canteen_id="*",
                variants=(VariantWeightSpec("aggressive_spicy", 1.0),),
            )
        ]
        verdict = self.svc.allocate_slot(ood_ingress, rules)
        self.assertEqual(verdict.assigned_variant, "control_baseline")


if __name__ == "__main__":
    unittest.main()
