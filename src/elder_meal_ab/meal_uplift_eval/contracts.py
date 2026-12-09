"""Data contracts for temperature-calibrated dish uplift, Decimal probability conservation, and Helmholtz OOD."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


class UpliftEvalError(ValueError):
    """Raised when dish logits or calibration temperature violate numerical contracts."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


@dataclass(frozen=True)
class DishCandidateScore:
    """Candidate elder dish with raw recommendation logit, logging propensity, and expected waste."""

    dish_id: str
    raw_logit: float
    propensity: float = 0.5
    expected_waste: float = 0.1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HelmholtzOodDecision:
    """Helmholtz free-energy out-of-distribution rejection outcome."""

    free_energy: float
    threshold: float
    ood_rejected: bool
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CalibratedUpliftReport:
    """Calibrated dish probability distribution, Decimal unity audit, OOD decision, and IPS uplift."""

    request_id: str
    assigned_variant: str
    temperature: float
    logsumexp: float
    probabilities: dict[str, float]
    decimal_probabilities: dict[str, Decimal]
    decimal_sum: Decimal
    unity_verified: bool
    helmholtz_ood: HelmholtzOodDecision
    ips_expected_waste: float
    ips_uplift_score: float
    top_dish_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "assigned_variant": self.assigned_variant,
            "temperature": self.temperature,
            "logsumexp": self.logsumexp,
            "probabilities": dict(self.probabilities),
            "decimal_probabilities": {k: format(v, "f") for k, v in self.decimal_probabilities.items()},
            "decimal_sum": format(self.decimal_sum, "f"),
            "unity_verified": self.unity_verified,
            "helmholtz_ood": self.helmholtz_ood.to_dict(),
            "ips_expected_waste": self.ips_expected_waste,
            "ips_uplift_score": self.ips_uplift_score,
            "top_dish_id": self.top_dish_id,
        }
