"""Data contracts and domain errors for optimistic-locked experiment publishing and rollback."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class EffectiveWindowConflictError(ValueError):
    """Raised when an experiment effective window overlaps another active policy in the same scope."""

    def __init__(self, exp_id: str, conflicts: list[dict[str, Any]]) -> None:
        self.code = "EFFECTIVE_WINDOW_OVERLAP"
        self.exp_id = exp_id
        self.conflicts = conflicts
        super().__init__(
            f"Experiment '{exp_id}' effective interval overlaps {len(conflicts)} active experiment(s)."
        )

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "exp_id": self.exp_id, "conflicts": self.conflicts}


@dataclass(frozen=True)
class ExperimentSpec:
    """Published or staged experiment specification for elder meal routing."""

    exp_id: str
    layer_id: str
    domain_type: str
    canteen_id: str
    window_start: str
    window_end: str
    traffic_pct: float
    variants: tuple[dict[str, Any], ...]
    expected_version: int = 0
    dietary_tags: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_id": self.exp_id,
            "layer_id": self.layer_id,
            "domain_type": self.domain_type,
            "canteen_id": self.canteen_id,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "traffic_pct": self.traffic_pct,
            "variants": [dict(v) for v in self.variants],
            "expected_version": self.expected_version,
            "dietary_tags": list(self.dietary_tags),
        }


@dataclass(frozen=True)
class PublishOutcome:
    """Result returned by optimistic experiment publish including propagated config_hash."""

    exp_id: str
    version: int
    status: str
    config_hash: str
    invalidated_stages: dict[str, int]
    window_conflicts: tuple[dict[str, Any], ...]
    experiment: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_id": self.exp_id,
            "version": self.version,
            "status": self.status,
            "config_hash": self.config_hash,
            "invalidated_stages": dict(self.invalidated_stages),
            "window_conflicts": list(self.window_conflicts),
            "experiment": dict(self.experiment),
        }


@dataclass(frozen=True)
class RollbackOutcome:
    """Result returned when an experiment is tripped or rolled back to control baseline."""

    exp_id: str
    from_version: int
    to_version: int
    status: str
    config_hash: str
    invalidated_stages: dict[str, int]
    voucher: dict[str, Any]
    experiment: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_id": self.exp_id,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "status": self.status,
            "config_hash": self.config_hash,
            "invalidated_stages": dict(self.invalidated_stages),
            "voucher": dict(self.voucher),
            "experiment": dict(self.experiment),
        }
