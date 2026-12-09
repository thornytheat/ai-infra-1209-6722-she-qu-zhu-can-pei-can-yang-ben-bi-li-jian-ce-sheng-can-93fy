"""Orthogonal layer matrix, iterative Tarjan cycle guard, priority arbitration, and quota allocation."""

from elder_meal_ab.meal_ortho_slots.contracts import (
    DOMAIN_PRIORITY_RANKS,
    LayerCycleError,
    LayerTopologyNode,
    OrthoLayerRule,
    QuotaAllocationResult,
    QuotaConservationError,
    RuleConflictRecord,
    SlotAllocationVerdict,
)
from elder_meal_ab.meal_ortho_slots.service import OrthoSlotService

__all__ = [
    "DOMAIN_PRIORITY_RANKS",
    "LayerCycleError",
    "LayerTopologyNode",
    "OrthoLayerRule",
    "OrthoSlotService",
    "QuotaAllocationResult",
    "QuotaConservationError",
    "RuleConflictRecord",
    "SlotAllocationVerdict",
]
