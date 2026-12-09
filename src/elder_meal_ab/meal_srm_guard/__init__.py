"""Chi-square Sample Ratio Mismatch (SRM) detector and Welford streaming variance monitor."""

from elder_meal_ab.meal_srm_guard.contracts import (
    SrmGuardReport,
    SrmValidationError,
    VariantSrmDetail,
    VariantWasteBatch,
    WelfordStats,
)
from elder_meal_ab.meal_srm_guard.service import MealSrmGuardService

__all__ = [
    "MealSrmGuardService",
    "SrmGuardReport",
    "SrmValidationError",
    "VariantSrmDetail",
    "VariantWasteBatch",
    "WelfordStats",
]
