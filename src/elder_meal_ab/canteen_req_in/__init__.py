"""Module for elder-canteen request validation, salted bucketing, UTC half-open windows, and dietary screening."""

from elder_meal_ab.canteen_req_in.contracts import (
    DietaryProfileRule,
    MealFlightWindow,
    MealIngressVerdict,
    MealRecommendRequest,
    MealRequestValidationError,
    OodDietaryCheck,
    SaltedBucketAssignment,
    WindowOverlapConflict,
)
from elder_meal_ab.canteen_req_in.service import CanteenIngressService

__all__ = [
    "CanteenIngressService",
    "DietaryProfileRule",
    "MealFlightWindow",
    "MealIngressVerdict",
    "MealRecommendRequest",
    "MealRequestValidationError",
    "OodDietaryCheck",
    "SaltedBucketAssignment",
    "WindowOverlapConflict",
]
