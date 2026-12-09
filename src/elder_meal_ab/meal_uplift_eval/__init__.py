"""Shifted LogSumExp/Softmax uplift evaluation, Decimal unity check, ECE calibration, and Helmholtz OOD."""

from elder_meal_ab.meal_uplift_eval.contracts import (
    CalibratedUpliftReport,
    DishCandidateScore,
    HelmholtzOodDecision,
    UpliftEvalError,
)
from elder_meal_ab.meal_uplift_eval.service import MealUpliftEvalService

__all__ = [
    "CalibratedUpliftReport",
    "DishCandidateScore",
    "HelmholtzOodDecision",
    "MealUpliftEvalService",
    "UpliftEvalError",
]
