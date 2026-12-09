"""Data contracts for Welford plate-waste variance monitoring and Chi-square SRM detection."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class SrmValidationError(ValueError):
    """Raised when telemetry batches or expected ratios violate SRM evaluation invariants."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


@dataclass(frozen=True)
class VariantWasteBatch:
    """Observed serving, dish-return, and plate-waste ratio telemetry for one experiment variant."""

    variant_id: str
    served_count: int
    returned_count: int
    waste_observations: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WelfordStats:
    """Single-pass Welford online mean, M2 variance, and epsilon-stabilized standard deviation."""

    count: int
    mean: float
    m2: float
    sample_variance: float
    stabilized_std: float
    zero_variance: bool
    eps: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VariantSrmDetail:
    """Per-variant SRM deviation, return rate, and Welford waste statistics."""

    variant_id: str
    served_count: int
    expected_count: float
    expected_ratio: float
    observed_ratio: float
    returned_count: int
    return_rate: float
    waste_stats: WelfordStats
    z_score_vs_control: float
    empty_bucket: bool
    zero_waste_baseline: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "served_count": self.served_count,
            "expected_count": self.expected_count,
            "expected_ratio": self.expected_ratio,
            "observed_ratio": self.observed_ratio,
            "returned_count": self.returned_count,
            "return_rate": self.return_rate,
            "waste_stats": self.waste_stats.to_dict(),
            "z_score_vs_control": self.z_score_vs_control,
            "empty_bucket": self.empty_bucket,
            "zero_waste_baseline": self.zero_waste_baseline,
        }


@dataclass(frozen=True)
class SrmGuardReport:
    """Aggregated SRM Chi-square test and plate-waste statistical monitor report."""

    exp_id: str
    status_code: str
    total_served: int
    degrees_of_freedom: int
    chi2_statistic: float
    p_value: float
    srm_detected: bool
    empty_bucket_count: int
    zero_waste_bucket_count: int
    macro_return_rate: float
    micro_return_rate: float
    variants: dict[str, VariantSrmDetail]

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_id": self.exp_id,
            "status_code": self.status_code,
            "total_served": self.total_served,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi2_statistic": self.chi2_statistic,
            "p_value": self.p_value,
            "srm_detected": self.srm_detected,
            "empty_bucket_count": self.empty_bucket_count,
            "zero_waste_bucket_count": self.zero_waste_bucket_count,
            "macro_return_rate": self.macro_return_rate,
            "micro_return_rate": self.micro_return_rate,
            "variants": {k: v.to_dict() for k, v in self.variants.items()},
        }
