"""Data contracts for config-hash-bound verdict ledger, voucher archive, and atomic exports."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class ConfigHashMismatchError(ValueError):
    """Raised when a verdict or voucher references an outdated or mismatched config_hash."""

    def __init__(self, expected_hash: str, actual_hash: str, entity_id: str) -> None:
        self.code = "CONFIG_HASH_MISMATCH"
        self.expected_hash = expected_hash
        self.actual_hash = actual_hash
        self.entity_id = entity_id
        super().__init__(
            f"Entity '{entity_id}' config_hash '{actual_hash}' does not match expected '{expected_hash}'."
        )


@dataclass(frozen=True)
class RoutingVerdictReceipt:
    """Persisted orthogonal routing verdict combined with uplift calibration & OOD audit."""

    verdict_id: str
    request_id: str
    diner_hash: str
    canteen_id: str
    meal_slot: str
    exp_id: str
    layer_id: str
    bucket_id: int
    assigned_variant: str
    winning_rule_id: str
    winning_priority: int
    config_hash: str
    ood_rejected: bool
    ood_reason: str
    ips_uplift_score: float
    top_dish_id: str | None
    conflict_count: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LedgerSnapshot:
    """Aggregated view of routing verdicts, rollback vouchers, and cache state."""

    active_config_hash: str
    verdict_count: int
    voucher_count: int
    ood_rejection_count: int
    cache_hit: bool
    verdicts: tuple[dict[str, Any], ...]
    vouchers: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "verdict_count": self.verdict_count,
            "voucher_count": self.voucher_count,
            "ood_rejection_count": self.ood_rejection_count,
            "cache_hit": self.cache_hit,
            "verdicts": list(self.verdicts),
            "vouchers": list(self.vouchers),
        }


@dataclass(frozen=True)
class LedgerExportResult:
    """Outcome of atomic JSON ledger export including read-only/unwritable fallback metadata."""

    exported: bool
    degraded: bool
    target_path: str
    fallback_path: str | None
    error_code: str
    reason: str
    snapshot_hash: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
