"""Unit tests for canteen_req_in salted bucketing, UTC half-open windows, and dietary screening."""

from __future__ import annotations

import unittest

from elder_meal_ab.canteen_req_in import (
    CanteenIngressService,
    MealFlightWindow,
    MealRequestValidationError,
)


class TestCanteenReqIn(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CanteenIngressService()
        self.base_req = {
            "request_id": "req_01",
            "diner_id": "elder_8001",
            "canteen_id": "canteen_changshou_01",
            "meal_slot": "lunch",
            "requested_at": "2026-12-06T11:00:00Z",
            "dietary_tag": "standard_balanced",
            "sodium_mg": 510.0,
            "glycemic_load": 19.0,
            "texture_grade": "regular",
        }

    def test_deterministic_salted_bucketing_across_layers(self) -> None:
        res1 = self.svc.process_request(self.base_req)
        res2 = self.svc.process_request(self.base_req)
        self.assertEqual(res1.diner_hash, res2.diner_hash)
        b_tex = res1.layer_buckets["texture_adaptation"].bucket_id
        b_por = res1.layer_buckets["portion_nutrition_rank"].bucket_id
        self.assertEqual(b_tex, res2.layer_buckets["texture_adaptation"].bucket_id)
        self.assertNotEqual(b_tex, b_por)
        self.assertTrue(0 <= b_tex < 1000)

    def test_strict_half_open_boundary_assignment_without_overlap(self) -> None:
        breakfast = MealFlightWindow("fl_bf", "breakfast", "2026-12-06T06:00:00Z", "2026-12-06T11:00:00Z")
        lunch = MealFlightWindow("fl_ln", "lunch", "2026-12-06T11:00:00Z", "2026-12-06T14:00:00Z")
        self.assertFalse(self.svc.is_timestamp_in_window("2026-12-06T11:00:00Z", breakfast))
        self.assertTrue(self.svc.is_timestamp_in_window("2026-12-06T11:00:00Z", lunch))
        self.assertFalse(self.svc.is_timestamp_in_window("2026-12-06T14:00:00Z", lunch))

        adjacent_same_slot = [
            MealFlightWindow("fl_a", "lunch", "2026-12-06T06:00:00Z", "2026-12-06T11:00:00Z"),
            MealFlightWindow("fl_b", "lunch", "2026-12-06T11:00:00Z", "2026-12-06T14:00:00Z"),
        ]
        self.assertEqual(self.svc.check_window_overlaps(adjacent_same_slot), [])

    def test_overlapping_flight_windows_flagged_explicitly(self) -> None:
        overlapping = [
            MealFlightWindow("fl_v1", "lunch", "2026-12-06T11:00:00Z", "2026-12-06T14:00:00Z"),
            MealFlightWindow("fl_v2", "lunch", "2026-12-06T13:00:00Z", "2026-12-06T15:00:00Z"),
        ]
        conflicts = self.svc.check_window_overlaps(overlapping)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["reason_code"], "EFFECTIVE_WINDOW_OVERLAP")
        self.assertEqual(conflicts[0]["overlap_start"], "2026-12-06T13:00:00Z")
        self.assertEqual(conflicts[0]["overlap_end"], "2026-12-06T14:00:00Z")

    def test_naive_timestamp_and_inverted_window_rejected(self) -> None:
        bad_req = dict(self.base_req, requested_at="2026-12-06T11:30:00")
        with self.assertRaises(MealRequestValidationError) as ctx:
            self.svc.parse_request(bad_req)
        self.assertEqual(ctx.exception.code, "NAIVE_TIMESTAMP_FORBIDDEN")

        inverted = [MealFlightWindow("fl_bad", "lunch", "2026-12-06T14:00:00Z", "2026-12-06T14:00:00Z")]
        with self.assertRaises(MealRequestValidationError) as win_ctx:
            self.svc.check_window_overlaps(inverted)
        self.assertEqual(win_ctx.exception.code, "INVALID_MEAL_WINDOW")

    def test_dietary_ood_and_texture_incompatibility_screening(self) -> None:
        unsafe = dict(
            self.base_req,
            dietary_tag="dysphagia_puree",
            sodium_mg=1200.0,
            glycemic_load=35.0,
            texture_grade="regular",
        )
        verdict = self.svc.process_request(unsafe)
        self.assertTrue(verdict.dietary_check.is_ood)
        self.assertTrue(verdict.dietary_check.clinical_hold_required)
        self.assertGreaterEqual(len(verdict.dietary_check.violations), 3)

    def test_salt_rotation_changes_bucket_deterministically(self) -> None:
        v1 = self.svc.process_request(self.base_req, layer_salts_override={"texture_adaptation": "salt_alpha"})
        v2 = self.svc.process_request(self.base_req, layer_salts_override={"texture_adaptation": "salt_beta"})
        self.assertNotEqual(
            v1.layer_buckets["texture_adaptation"].bucket_id,
            v2.layer_buckets["texture_adaptation"].bucket_id,
        )

    def test_empty_diner_or_invalid_slot_raises_structured_code(self) -> None:
        with self.assertRaises(MealRequestValidationError) as ctx:
            self.svc.parse_request(dict(self.base_req, diner_id="   "))
        self.assertEqual(ctx.exception.code, "EMPTY_DINER_ID")

        with self.assertRaises(MealRequestValidationError) as slot_ctx:
            self.svc.parse_request(dict(self.base_req, meal_slot="midnight_snack"))
        self.assertEqual(slot_ctx.exception.code, "INVALID_MEAL_SLOT")


if __name__ == "__main__":
    unittest.main()
