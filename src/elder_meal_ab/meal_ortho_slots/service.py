"""Service facade for orthogonal slot allocation, cycle validation, and config-hash caching."""

from __future__ import annotations

from typing import Any, Sequence

from elder_meal_ab.canteen_req_in.contracts import MealIngressVerdict
from elder_meal_ab.core.meal_wal_store import StageCacheRegistry, compute_config_hash
from elder_meal_ab.meal_ortho_slots.contracts import (
    LayerTopologyNode,
    OrthoLayerRule,
    QuotaAllocationResult,
    RuleConflictRecord,
    SlotAllocationVerdict,
)
from elder_meal_ab.meal_ortho_slots.slot_arbitrator import (
    allocate_buckets_largest_remainder,
    arbitrate_rules_deterministic,
    assign_variant_from_bucket,
    build_verdict_id,
    detect_layer_cycles_tarjan,
)


class OrthoSlotService:
    """Orthogonal layer slot allocator with non-recursive Tarjan DAG validation and config-hash cache."""

    STAGE_NAME = "meal_ortho_slots"

    def __init__(
        self,
        cache_registry: StageCacheRegistry | None = None,
        bucket_total: int = 1000,
    ) -> None:
        self.cache_registry = cache_registry or StageCacheRegistry()
        self.bucket_total = int(bucket_total)

    def validate_topology(self, nodes: Sequence[LayerTopologyNode]) -> list[str]:
        """Validate orthogonal layer dependency graph has no cycles via iterative Tarjan SCC."""
        return detect_layer_cycles_tarjan(nodes)

    def invalidate_cache(self, active_config_hash: str) -> int:
        """Invalidate cached slot allocation quotas belonging to older config hashes."""
        return self.cache_registry.invalidate_for_config(self.STAGE_NAME, active_config_hash)

    def compute_rule_config_hash(self, rules: Sequence[OrthoLayerRule]) -> str:
        """Compute canonical SHA-256 hash over active orthogonal rules."""
        serialized = [
            {
                "rule_id": r.rule_id,
                "exp_id": r.exp_id,
                "layer_id": r.layer_id,
                "domain_type": r.domain_type,
                "canteen_id": r.canteen_id,
                "traffic_pct": r.traffic_pct,
                "dietary_tags": list(r.dietary_tags),
                "explicit_priority": r.explicit_priority,
                "variants": [{"variant_id": v.variant_id, "weight": v.weight} for v in r.variants],
            }
            for r in sorted(rules, key=lambda item: item.rule_id)
        ]
        return compute_config_hash(serialized)

    def allocate_slot(
        self,
        ingress: MealIngressVerdict,
        rules: Sequence[OrthoLayerRule],
        topology: Sequence[LayerTopologyNode] = (),
        active_config_hash: str | None = None,
    ) -> SlotAllocationVerdict:
        """Arbitrate matching rules, allocate conserved bucket quotas, and return routing verdict."""
        if topology:
            detect_layer_cycles_tarjan(topology)

        cfg_hash = active_config_hash or self.compute_rule_config_hash(rules)
        winner, conflicts = arbitrate_rules_deterministic(
            rules=rules,
            canteen_id=ingress.request.canteen_id,
            dietary_tag=ingress.request.dietary_tag,
            clinical_hold_required=ingress.dietary_check.clinical_hold_required or ingress.dietary_check.is_ood,
        )

        cache_digest = f"{winner.rule_id}:{winner.exp_id}:{winner.layer_id}"
        cached = self.cache_registry.get(self.STAGE_NAME, cfg_hash, cache_digest)
        cache_hit = cached is not None
        if cached is not None:
            quota = QuotaAllocationResult(
                layer_id=cached["layer_id"],
                bucket_total=int(cached["bucket_total"]),
                allocations=dict(cached["allocations"]),
                bucket_ranges={k: (int(v[0]), int(v[1])) for k, v in cached["bucket_ranges"].items()},
            )
        else:
            quota = allocate_buckets_largest_remainder(
                layer_id=winner.layer_id,
                variants=winner.variants,
                traffic_pct=winner.traffic_pct,
                bucket_total=self.bucket_total,
            )
            self.cache_registry.put(self.STAGE_NAME, cfg_hash, cache_digest, quota.to_dict())

        layer_bucket = ingress.layer_buckets.get(winner.layer_id)
        if layer_bucket is None and ingress.layer_buckets:
            first_key = sorted(ingress.layer_buckets)[0]
            layer_bucket = ingress.layer_buckets[first_key]
        bucket_id = layer_bucket.bucket_id if layer_bucket is not None else 0

        if ingress.dietary_check.is_ood:
            assigned_variant = "clinical_safe_menu" if winner.domain_type == "clinical_diet_hold" else "control_baseline"
        else:
            assigned_variant = assign_variant_from_bucket(bucket_id, quota)

        verdict_id = build_verdict_id(ingress.request.request_id, winner.exp_id, cfg_hash)
        return SlotAllocationVerdict(
            verdict_id=verdict_id,
            request_id=ingress.request.request_id,
            diner_hash=ingress.diner_hash,
            canteen_id=ingress.request.canteen_id,
            meal_slot=ingress.request.meal_slot,
            winning_rule_id=winner.rule_id,
            winning_domain_type=winner.domain_type,
            winning_priority=winner.resolved_priority(),
            exp_id=winner.exp_id,
            layer_id=winner.layer_id,
            bucket_id=bucket_id,
            assigned_variant=assigned_variant,
            config_hash=cfg_hash,
            cache_hit=cache_hit,
            conflict_records=tuple(conflicts),
            quota_allocations=dict(quota.allocations),
        )
