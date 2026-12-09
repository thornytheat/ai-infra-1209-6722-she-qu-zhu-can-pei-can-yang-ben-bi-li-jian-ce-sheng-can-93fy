"""Service facade for validating elder-canteen requests, resolving flight windows, and assigning buckets."""

from __future__ import annotations

from typing import Any, Sequence

from elder_meal_ab.canteen_req_in.contracts import (
    DietaryProfileRule,
    MealFlightWindow,
    MealIngressVerdict,
    MealRecommendRequest,
    SaltedBucketAssignment,
)
from elder_meal_ab.canteen_req_in.salted_bucketing import (
    DEFAULT_DIETARY_RULES,
    compute_diner_hash,
    compute_salted_bucket,
    detect_window_overlaps,
    evaluate_dietary_signal,
    normalize_meal_request,
    parse_utc_iso,
    resolve_active_flight,
    timestamp_in_half_open,
    validate_half_open_window,
)


class CanteenIngressService:
    """Ingress service handling request normalization, salted layer bucketing, and dietary OOD guards."""

    def __init__(
        self,
        layer_salts: dict[str, str] | None = None,
        bucket_total: int = 1000,
        dietary_rules: dict[str, DietaryProfileRule] | None = None,
    ) -> None:
        self.layer_salts = dict(
            layer_salts
            or {
                "texture_adaptation": "elder_texture_salt_v3",
                "portion_nutrition_rank": "elder_portion_salt_v2",
                "low_sodium_clinical_hold": "elder_clinical_salt_v1",
                "canteen_exclusive_pilot": "elder_canteen_excl_v1",
            }
        )
        self.bucket_total = int(bucket_total)
        self.dietary_rules = dict(dietary_rules or DEFAULT_DIETARY_RULES)

    def parse_request(self, payload: dict[str, Any]) -> MealRecommendRequest:
        """Validate and normalize raw request dictionary."""
        return normalize_meal_request(payload)

    def check_window_overlaps(self, windows: Sequence[MealFlightWindow]) -> list[dict[str, Any]]:
        """Validate [start, end) flight windows and return serialized overlap conflicts."""
        return [c.to_dict() for c in detect_window_overlaps(windows)]

    def is_timestamp_in_window(self, requested_at: str, window: MealFlightWindow) -> bool:
        """Check whether timestamp falls inside strict half-open [start, end)."""
        ts = parse_utc_iso(requested_at, "requested_at")
        start_dt, end_dt = validate_half_open_window(window)
        return timestamp_in_half_open(ts, start_dt, end_dt)

    def process_request(
        self,
        payload: dict[str, Any] | MealRecommendRequest,
        flight_windows: Sequence[MealFlightWindow] = (),
        layer_salts_override: dict[str, str] | None = None,
    ) -> MealIngressVerdict:
        """Execute full ingress check: normalize, resolve flight, bucket across layers, and screen diet."""
        req = payload if isinstance(payload, MealRecommendRequest) else normalize_meal_request(payload)
        salts = layer_salts_override if layer_salts_override is not None else self.layer_salts
        active_flight_id, overlaps = resolve_active_flight(req.requested_at, req.meal_slot, flight_windows)

        buckets: dict[str, SaltedBucketAssignment] = {}
        for layer_id in sorted(salts):
            buckets[layer_id] = compute_salted_bucket(
                diner_id=req.diner_id,
                canteen_id=req.canteen_id,
                meal_slot=req.meal_slot,
                layer_id=layer_id,
                salt=salts[layer_id],
                bucket_total=self.bucket_total,
            )

        dietary_check = evaluate_dietary_signal(req, self.dietary_rules)
        diner_hash = compute_diner_hash(req.diner_id, req.canteen_id)
        return MealIngressVerdict(
            request=req,
            diner_hash=diner_hash,
            active_flight_id=active_flight_id,
            window_overlaps=tuple(overlaps),
            layer_buckets=buckets,
            dietary_check=dietary_check,
        )
