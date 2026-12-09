"""Ledger archival, config-hash validation, snapshot caching, and atomic JSON export."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from elder_meal_ab.core.meal_wal_store import (
    MealWalStore,
    StageCacheRegistry,
    atomic_write_json,
    compute_config_hash,
)
from elder_meal_ab.meal_ab_ledger.contracts import (
    ConfigHashMismatchError,
    LedgerExportResult,
    LedgerSnapshot,
    RoutingVerdictReceipt,
)
from elder_meal_ab.meal_ortho_slots.contracts import SlotAllocationVerdict
from elder_meal_ab.meal_uplift_eval.contracts import CalibratedUpliftReport
from elder_meal_ab.waste_breaker.contracts import RollbackVoucher


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def assemble_verdict_receipt(
    slot_verdict: SlotAllocationVerdict,
    uplift_report: CalibratedUpliftReport,
    expected_config_hash: str | None = None,
    created_at: str | None = None,
) -> RoutingVerdictReceipt:
    """Assemble an immutable RoutingVerdictReceipt verifying optional expected_config_hash."""
    if expected_config_hash is not None and slot_verdict.config_hash != expected_config_hash:
        raise ConfigHashMismatchError(
            expected_hash=expected_config_hash,
            actual_hash=slot_verdict.config_hash,
            entity_id=slot_verdict.verdict_id,
        )
    return RoutingVerdictReceipt(
        verdict_id=slot_verdict.verdict_id,
        request_id=slot_verdict.request_id,
        diner_hash=slot_verdict.diner_hash,
        canteen_id=slot_verdict.canteen_id,
        meal_slot=slot_verdict.meal_slot,
        exp_id=slot_verdict.exp_id,
        layer_id=slot_verdict.layer_id,
        bucket_id=slot_verdict.bucket_id,
        assigned_variant=uplift_report.assigned_variant,
        winning_rule_id=slot_verdict.winning_rule_id,
        winning_priority=slot_verdict.winning_priority,
        config_hash=slot_verdict.config_hash,
        ood_rejected=uplift_report.helmholtz_ood.ood_rejected,
        ood_reason=uplift_report.helmholtz_ood.reason_code,
        ips_uplift_score=uplift_report.ips_uplift_score,
        top_dish_id=uplift_report.top_dish_id,
        conflict_count=len(slot_verdict.conflict_records),
        created_at=created_at or _utc_now(),
    )


class VoucherLedgerEngine:
    """Manages verdict/voucher storage, config-hash cache invalidation, and atomic JSON exports."""

    STAGE_NAME = "meal_ab_ledger"

    def __init__(self, store: MealWalStore, cache_registry: StageCacheRegistry) -> None:
        self.store = store
        self.cache_registry = cache_registry

    def record_verdict(self, receipt: RoutingVerdictReceipt) -> RoutingVerdictReceipt:
        self.store.save_routing_verdict(receipt.to_dict())
        self.cache_registry.invalidate_for_config(self.STAGE_NAME, "__force_refresh__")
        return receipt

    def record_voucher(self, voucher: RollbackVoucher | dict[str, Any]) -> dict[str, Any]:
        payload = voucher.to_dict() if isinstance(voucher, RollbackVoucher) else dict(voucher)
        self.store.save_rollback_voucher(payload)
        self.cache_registry.invalidate_for_config(self.STAGE_NAME, "__force_refresh__")
        return payload

    def build_snapshot(self, active_config_hash: str, limit: int = 100) -> LedgerSnapshot:
        upstream_digest = f"limit={limit}"
        cached = self.cache_registry.get(self.STAGE_NAME, active_config_hash, upstream_digest)
        if cached is not None:
            return LedgerSnapshot(
                active_config_hash=cached["active_config_hash"],
                verdict_count=int(cached["verdict_count"]),
                voucher_count=int(cached["voucher_count"]),
                ood_rejection_count=int(cached["ood_rejection_count"]),
                cache_hit=True,
                verdicts=tuple(cached["verdicts"]),
                vouchers=tuple(cached["vouchers"]),
            )

        verdicts = tuple(self.store.list_routing_verdicts(limit=limit))
        vouchers = tuple(self.store.list_rollback_vouchers(limit=limit))
        ood_count = sum(1 for v in verdicts if v.get("ood_rejected"))
        snapshot = LedgerSnapshot(
            active_config_hash=active_config_hash,
            verdict_count=len(verdicts),
            voucher_count=len(vouchers),
            ood_rejection_count=ood_count,
            cache_hit=False,
            verdicts=verdicts,
            vouchers=vouchers,
        )
        self.cache_registry.put(self.STAGE_NAME, active_config_hash, upstream_digest, snapshot.to_dict())
        return snapshot

    def export_snapshot(
        self,
        snapshot: LedgerSnapshot,
        target_path: Path | str,
        fallback_dir: Path | str | None = None,
    ) -> LedgerExportResult:
        payload = snapshot.to_dict()
        snapshot_hash = compute_config_hash(payload)
        payload["snapshot_hash"] = snapshot_hash
        notice = atomic_write_json(target_path=target_path, payload=payload, fallback_dir=fallback_dir)
        return LedgerExportResult(
            exported=(not notice.degraded) or (notice.fallback_path is not None),
            degraded=notice.degraded,
            target_path=notice.target_path,
            fallback_path=notice.fallback_path,
            error_code=notice.error_code,
            reason=notice.reason,
            snapshot_hash=snapshot_hash,
        )
