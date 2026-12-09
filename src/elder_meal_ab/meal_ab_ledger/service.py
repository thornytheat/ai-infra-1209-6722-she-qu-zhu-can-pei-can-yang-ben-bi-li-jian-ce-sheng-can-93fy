"""Service facade for verdict/voucher archival, config-hash ledger queries, and atomic exports."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from elder_meal_ab.core.meal_wal_store import MealWalStore, StageCacheRegistry
from elder_meal_ab.meal_ab_ledger.contracts import (
    LedgerExportResult,
    LedgerSnapshot,
    RoutingVerdictReceipt,
)
from elder_meal_ab.meal_ab_ledger.voucher_ledger import (
    VoucherLedgerEngine,
    assemble_verdict_receipt,
)
from elder_meal_ab.meal_exp_hub.contracts import RollbackOutcome
from elder_meal_ab.meal_ortho_slots.contracts import SlotAllocationVerdict
from elder_meal_ab.meal_uplift_eval.contracts import CalibratedUpliftReport
from elder_meal_ab.waste_breaker.contracts import RollbackVoucher


class MealAbLedgerService:
    """Manages config-hash-bound verdict receipts, rollback vouchers, and atomic JSON exports."""

    STAGE_NAME = "meal_ab_ledger"

    def __init__(
        self,
        store: MealWalStore,
        cache_registry: StageCacheRegistry | None = None,
    ) -> None:
        self.store = store
        self.cache_registry = cache_registry or StageCacheRegistry(store=store)
        self._engine = VoucherLedgerEngine(store=self.store, cache_registry=self.cache_registry)

    def archive_routing_verdict(
        self,
        slot_verdict: SlotAllocationVerdict,
        uplift_report: CalibratedUpliftReport,
        expected_config_hash: str | None = None,
    ) -> RoutingVerdictReceipt:
        """Persist a routing verdict receipt bound to config_hash and OOD audit status."""
        receipt = assemble_verdict_receipt(
            slot_verdict=slot_verdict,
            uplift_report=uplift_report,
            expected_config_hash=expected_config_hash,
        )
        return self._engine.record_verdict(receipt)

    def archive_rollback_voucher(self, voucher: RollbackVoucher | RollbackOutcome | dict[str, Any]) -> dict[str, Any]:
        """Persist a plate-waste rollback voucher into the WAL ledger."""
        payload = voucher.voucher if isinstance(voucher, RollbackOutcome) else voucher
        return self._engine.record_voucher(payload)

    def invalidate_cache(self, active_config_hash: str) -> int:
        """Invalidate cached ledger summaries when active_config_hash changes."""
        return self.cache_registry.invalidate_for_config(self.STAGE_NAME, active_config_hash)

    def query_ledger(self, active_config_hash: str, limit: int = 100) -> LedgerSnapshot:
        """Return config-hash-verified ledger snapshot of verdicts and vouchers."""
        return self._engine.build_snapshot(active_config_hash=active_config_hash, limit=limit)

    def export_ledger(
        self,
        active_config_hash: str,
        target_path: Path | str,
        limit: int = 100,
        fallback_dir: Path | str | None = None,
    ) -> LedgerExportResult:
        """Export current ledger snapshot atomically to JSON with unwritable path fallback."""
        snapshot = self.query_ledger(active_config_hash=active_config_hash, limit=limit)
        return self._engine.export_snapshot(snapshot=snapshot, target_path=target_path, fallback_dir=fallback_dir)
