"""Contracts and error definitions for orthogonal layer slot allocation and priority arbitration."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

DOMAIN_PRIORITY_RANKS: dict[str, int] = {
    "clinical_diet_hold": 400,
    "exclusive_canteen": 300,
    "orthogonal_layer": 200,
    "baseline": 100,
}


class LayerCycleError(ValueError):
    """Raised when orthogonal layer dependencies contain a cycle or self-loop."""

    def __init__(self, cycle_path: list[str]) -> None:
        self.code = "ORTHO_LAYER_CYCLE"
        self.cycle_path = list(cycle_path)
        super().__init__(f"Circular layer dependency detected: {' -> '.join(self.cycle_path)}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "cycle_path": self.cycle_path}


class QuotaConservationError(ValueError):
    """Raised when allocated bucket counts fail exact capacity conservation."""

    def __init__(self, expected_total: int, actual_total: int) -> None:
        self.code = "QUOTA_CONSERVATION_VIOLATION"
        self.expected_total = expected_total
        self.actual_total = actual_total
        super().__init__(f"Bucket quota conservation failed: expected {expected_total}, got {actual_total}.")


@dataclass(frozen=True)
class LayerTopologyNode:
    """Layer node in the orthogonal experiment dependency DAG."""

    layer_id: str
    salt: str
    domain_type: str
    depends_on: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class VariantWeightSpec:
    """Variant target traffic ratio within an experiment rule."""

    variant_id: str
    weight: float


@dataclass(frozen=True)
class OrthoLayerRule:
    """Candidate routing rule matching a canteen, meal slot, or dietary condition."""

    rule_id: str
    exp_id: str
    layer_id: str
    domain_type: str
    canteen_id: str
    variants: tuple[VariantWeightSpec, ...]
    traffic_pct: float = 1.0
    dietary_tags: tuple[str, ...] = field(default_factory=tuple)
    explicit_priority: int | None = None

    def resolved_priority(self) -> int:
        if self.explicit_priority is not None:
            return int(self.explicit_priority)
        return DOMAIN_PRIORITY_RANKS.get(self.domain_type, 100)


@dataclass(frozen=True)
class RuleConflictRecord:
    """Structured record documenting a lower-priority rule shadowed during arbitration."""

    winner_rule_id: str
    winner_priority: int
    shadowed_rule_id: str
    shadowed_exp_id: str
    shadowed_domain_type: str
    shadowed_priority: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class QuotaAllocationResult:
    """Largest-remainder integer bucket allocation across variants."""

    layer_id: str
    bucket_total: int
    allocations: dict[str, int]
    bucket_ranges: dict[str, tuple[int, int]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "bucket_total": self.bucket_total,
            "allocations": dict(self.allocations),
            "bucket_ranges": {k: [v[0], v[1]] for k, v in self.bucket_ranges.items()},
        }


@dataclass(frozen=True)
class SlotAllocationVerdict:
    """Deterministic routing verdict emitted by orthogonal slot arbitration."""

    verdict_id: str
    request_id: str
    diner_hash: str
    canteen_id: str
    meal_slot: str
    winning_rule_id: str
    winning_domain_type: str
    winning_priority: int
    exp_id: str
    layer_id: str
    bucket_id: int
    assigned_variant: str
    config_hash: str
    cache_hit: bool
    conflict_records: tuple[RuleConflictRecord, ...]
    quota_allocations: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict_id": self.verdict_id,
            "request_id": self.request_id,
            "diner_hash": self.diner_hash,
            "canteen_id": self.canteen_id,
            "meal_slot": self.meal_slot,
            "winning_rule_id": self.winning_rule_id,
            "winning_domain_type": self.winning_domain_type,
            "winning_priority": self.winning_priority,
            "exp_id": self.exp_id,
            "layer_id": self.layer_id,
            "bucket_id": self.bucket_id,
            "assigned_variant": self.assigned_variant,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "conflict_records": [c.to_dict() for c in self.conflict_records],
            "quota_allocations": dict(self.quota_allocations),
        }
