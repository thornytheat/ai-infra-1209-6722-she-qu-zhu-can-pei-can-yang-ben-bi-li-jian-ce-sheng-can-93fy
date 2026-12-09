"""Unit tests for meal_ab_ledger verdict archival, config-hash binding, and atomic JSON export."""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from elder_meal_ab.core import MealWalStore, StageCacheRegistry
from elder_meal_ab.meal_ab_ledger import ConfigHashMismatchError, MealAbLedgerService
from elder_meal_ab.meal_ortho_slots.contracts import SlotAllocationVerdict
from elder_meal_ab.meal_uplift_eval.contracts import CalibratedUpliftReport, HelmholtzOodDecision
from elder_meal_ab.waste_breaker.contracts import RollbackVoucher


class TestMealAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = MealWalStore(Path(self.tmpdir.name) / "ledger.sqlite3")
        self.cache = StageCacheRegistry(store=self.store)
        self.svc = MealAbLedgerService(store=self.store, cache_registry=self.cache)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _sample_verdict(self, cfg_hash: str = "hash_v1", req_id: str = "req_1") -> SlotAllocationVerdict:
        return SlotAllocationVerdict(
            verdict_id=f"VRD-{req_id}",
            request_id=req_id,
            diner_hash="dh_01",
            canteen_id="canteen_changshou_01",
            meal_slot="lunch",
            winning_rule_id="rule_1",
            winning_domain_type="orthogonal_layer",
            winning_priority=200,
            exp_id="exp_1",
            layer_id="texture_adaptation",
            bucket_id=234,
            assigned_variant="soft_v2",
            config_hash=cfg_hash,
            cache_hit=False,
            conflict_records=(),
            quota_allocations={"control_baseline": 500, "soft_v2": 500},
        )

    def _sample_uplift(self, req_id: str = "req_1") -> CalibratedUpliftReport:
        return CalibratedUpliftReport(
            request_id=req_id,
            assigned_variant="soft_v2",
            temperature=1.45,
            logsumexp=2.1,
            probabilities={"dish_a": 0.7, "dish_b": 0.3},
            decimal_probabilities={"dish_a": Decimal("0.700000"), "dish_b": Decimal("0.300000")},
            decimal_sum=Decimal("1.000000"),
            unity_verified=True,
            helmholtz_ood=HelmholtzOodDecision(free_energy=-3.0, threshold=-1.25, ood_rejected=False, reason_code="IN_DISTRIBUTION_OK"),
            ips_expected_waste=0.07,
            ips_uplift_score=0.05,
            top_dish_id="dish_a",
        )

    def test_archive_routing_verdict_and_query_snapshot_with_cache(self) -> None:
        receipt = self.svc.archive_routing_verdict(self._sample_verdict("hash_v1"), self._sample_uplift(), expected_config_hash="hash_v1")
        self.assertEqual(receipt.config_hash, "hash_v1")

        snap1 = self.svc.query_ledger("hash_v1")
        self.assertFalse(snap1.cache_hit)
        self.assertEqual(snap1.verdict_count, 1)

        snap2 = self.svc.query_ledger("hash_v1")
        self.assertTrue(snap2.cache_hit)

    def test_config_hash_mismatch_rejected_when_archiving(self) -> None:
        with self.assertRaises(ConfigHashMismatchError) as ctx:
            self.svc.archive_routing_verdict(self._sample_verdict("stale_hash"), self._sample_uplift(), expected_config_hash="fresh_hash")
        self.assertEqual(ctx.exception.code, "CONFIG_HASH_MISMATCH")

    def test_ledger_cache_invalidates_when_active_config_hash_changes(self) -> None:
        self.svc.archive_routing_verdict(self._sample_verdict("hash_v1"), self._sample_uplift())
        s1 = self.svc.query_ledger("hash_v1")
        self.assertFalse(s1.cache_hit)
        self.assertTrue(self.svc.query_ledger("hash_v1").cache_hit)

        removed = self.svc.invalidate_cache("hash_v2")
        self.assertGreaterEqual(removed, 1)
        s2 = self.svc.query_ledger("hash_v2")
        self.assertFalse(s2.cache_hit)
        self.assertEqual(s2.active_config_hash, "hash_v2")

    def test_archive_rollback_voucher_persisted_and_counted(self) -> None:
        voucher = RollbackVoucher(
            voucher_id="VCH-exp_1-abc123-v1t2",
            exp_id="exp_1",
            from_version=1,
            to_version=2,
            trigger_reason="PLATE_WASTE_EXCEEDED",
            breached_variants=("soft_v2",),
            waste_rate=0.31,
            srm_p_value=0.001,
            fallback_variant="control_baseline",
            config_hash="hash_v2",
            issued_at="2026-12-06T12:10:00Z",
        )
        self.svc.archive_rollback_voucher(voucher)
        snap = self.svc.query_ledger("hash_v2")
        self.assertEqual(snap.voucher_count, 1)
        self.assertEqual(snap.vouchers[0]["voucher_id"], "VCH-exp_1-abc123-v1t2")

    def test_atomic_json_export_succeeds_without_leftover_tmp_files(self) -> None:
        self.svc.archive_routing_verdict(self._sample_verdict("hash_exp"), self._sample_uplift())
        target = Path(self.tmpdir.name) / "exports" / "snapshot.json"
        res = self.svc.export_ledger("hash_exp", target)
        self.assertTrue(res.exported)
        self.assertFalse(res.degraded)
        self.assertTrue(target.is_file())
        parsed = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(parsed["verdict_count"], 1)
        self.assertEqual(parsed["snapshot_hash"], res.snapshot_hash)
        leftover_tmps = list(target.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_export_to_unwritable_file_parent_falls_back_deterministically(self) -> None:
        # Using a regular file as parent deterministically triggers NotADirectoryError even as UID 0
        blocker_file = Path(self.tmpdir.name) / "file_parent_blocker"
        blocker_file.write_text("not_a_dir", encoding="utf-8")
        target = blocker_file / "snapshot.json"
        fb_dir = Path(self.tmpdir.name) / "export_fallback"

        res = self.svc.export_ledger("hash_fb", target, fallback_dir=fb_dir)
        self.assertTrue(res.degraded)
        self.assertTrue(res.exported)
        self.assertEqual(res.error_code, "READ_ONLY_OR_UNWRITABLE_PATH")
        self.assertIsNotNone(res.fallback_path)
        assert res.fallback_path is not None
        self.assertTrue(Path(res.fallback_path).is_file())


if __name__ == "__main__":
    unittest.main()
