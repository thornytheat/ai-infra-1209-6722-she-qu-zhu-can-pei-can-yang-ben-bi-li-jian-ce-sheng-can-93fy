"""Data contracts and validation error definitions for elder-canteen recommendation ingress."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class MealRequestValidationError(ValueError):
    """Structured error raised when an elder-canteen request or flight window fails validation."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


@dataclass(frozen=True)
class DietaryProfileRule:
    """Nutritional safety bounds for an elder dietary classification."""

    dietary_tag: str
    max_sodium_mg: float
    max_glycemic_load: float
    allowed_textures: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MealFlightWindow:
    """Strict UTC half-open [window_start, window_end) meal-flight effective interval."""

    flight_id: str
    meal_slot: str
    window_start: str
    window_end: str
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WindowOverlapConflict:
    """Explicit conflict marker emitted when two effective windows intersect on the same scope."""

    left_id: str
    right_id: str
    scope: str
    overlap_start: str
    overlap_end: str
    reason_code: str = "EFFECTIVE_WINDOW_OVERLAP"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MealRecommendRequest:
    """Normalized elder-canteen dish recommendation request."""

    request_id: str
    diner_id: str
    canteen_id: str
    meal_slot: str
    requested_at: str
    dietary_tag: str
    sodium_mg: float
    glycemic_load: float
    texture_grade: str
    dish_candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "diner_id": self.diner_id,
            "canteen_id": self.canteen_id,
            "meal_slot": self.meal_slot,
            "requested_at": self.requested_at,
            "dietary_tag": self.dietary_tag,
            "sodium_mg": self.sodium_mg,
            "glycemic_load": self.glycemic_load,
            "texture_grade": self.texture_grade,
            "dish_candidates": [dict(c) for c in self.dish_candidates],
        }


@dataclass(frozen=True)
class SaltedBucketAssignment:
    """Deterministic SHA-256 salted bucket output for one orthogonal layer."""

    layer_id: str
    salt: str
    diner_hash: str
    bucket_id: int
    bucket_total: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OodDietaryCheck:
    """Dietary safety and out-of-distribution signal check result."""

    is_ood: bool
    clinical_hold_required: bool
    violations: tuple[str, ...]
    z_score_max: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MealIngressVerdict:
    """Complete ingress output combining bucket map, active flight, overlap flags, and dietary check."""

    request: MealRecommendRequest
    diner_hash: str
    active_flight_id: str | None
    window_overlaps: tuple[WindowOverlapConflict, ...]
    layer_buckets: dict[str, SaltedBucketAssignment]
    dietary_check: OodDietaryCheck

    def to_dict(self) -> dict[str, Any]:
        return {
            "request": self.request.to_dict(),
            "diner_hash": self.diner_hash,
            "active_flight_id": self.active_flight_id,
            "window_overlaps": [w.to_dict() for w in self.window_overlaps],
            "layer_buckets": {k: v.to_dict() for k, v in self.layer_buckets.items()},
            "dietary_check": self.dietary_check.to_dict(),
        }
