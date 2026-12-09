"""Data contracts for plate-waste guardrail circuit breaker and rollback vouchers."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any


class BreakerState(str, Enum):
    """Circuit breaker operational states."""

    CLOSED = "CLOSED"
    WARNING = "WARNING"
    TRIPPED = "TRIPPED"


@dataclass(frozen=True)
class BreakerPolicy:
    """Threshold policy governing automatic plate-waste and SRM tripping."""

    max_plate_waste_rate: float = 0.22
    max_waste_delta_over_control: float = 0.05
    max_dish_return_rate: float = 0.10
    min_srm_p_value: float = 0.005
    min_sample_size_per_variant: int = 20
    baseline_fallback_variant: str = "control_baseline"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RollbackVoucher:
    """Immutable rollback voucher issued when circuit breaker trips."""

    voucher_id: str
    exp_id: str
    from_version: int
    to_version: int
    trigger_reason: str
    breached_variants: tuple[str, ...]
    waste_rate: float
    srm_p_value: float
    fallback_variant: str
    config_hash: str
    issued_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BreakerEvaluation:
    """Circuit breaker decision report combining SRM report, breach diagnostics, and optional voucher."""

    exp_id: str
    state: BreakerState
    tripped: bool
    trigger_reasons: tuple[str, ...]
    breached_variants: tuple[str, ...]
    worst_waste_rate: float
    worst_return_rate: float
    srm_p_value: float
    active_variant_after_guard: str
    config_hash: str
    cache_hit: bool
    voucher: RollbackVoucher | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_id": self.exp_id,
            "state": self.state.value,
            "tripped": self.tripped,
            "trigger_reasons": list(self.trigger_reasons),
            "breached_variants": list(self.breached_variants),
            "worst_waste_rate": self.worst_waste_rate,
            "worst_return_rate": self.worst_return_rate,
            "srm_p_value": self.srm_p_value,
            "active_variant_after_guard": self.active_variant_after_guard,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "voucher": self.voucher.to_dict() if self.voucher is not None else None,
        }
