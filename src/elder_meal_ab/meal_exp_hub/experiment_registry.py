"""Experiment lifecycle registry with WAL optimistic locking, window overlap check, and cache invalidation."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Sequence

from elder_meal_ab.canteen_req_in.contracts import MealFlightWindow, MealRequestValidationError
from elder_meal_ab.canteen_req_in.service import CanteenIngressService
from elder_meal_ab.core.meal_wal_store import MealWalStore, StageCacheRegistry, compute_config_hash
from elder_meal_ab.meal_exp_hub.contracts import (
    EffectiveWindowConflictError,
    ExperimentSpec,
    PublishOutcome,
    RollbackOutcome,
)
from elder_meal_ab.meal_ortho_slots.contracts import OrthoLayerRule, VariantWeightSpec
from elder_meal_ab.meal_ortho_slots.service import OrthoSlotService
from elder_meal_ab.waste_breaker.contracts import RollbackVoucher
from elder_meal_ab.waste_breaker.service import WasteBreakerService


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detect_experiment_window_overlaps(
    candidate: ExperimentSpec,
    existing_experiments: Sequence[dict[str, Any]],
    ingress_service: CanteenIngressService,
) -> list[dict[str, Any]]:
    """Detect effective [start, end) overlaps with other active experiments in same layer/canteen."""
    probe_windows: list[MealFlightWindow] = [
        MealFlightWindow(
            flight_id=candidate.exp_id,
            meal_slot=f"{candidate.layer_id}:{candidate.canteen_id}",
            window_start=candidate.window_start,
            window_end=candidate.window_end,
            version=candidate.expected_version + 1,
        )
    ]
    for exp in existing_experiments:
        if exp["exp_id"] == candidate.exp_id:
            continue
        if exp.get("status") != "ACTIVE":
            continue
        if exp.get("layer_id") != candidate.layer_id:
            continue
        same_canteen = (
            exp.get("canteen_id") == candidate.canteen_id
            or exp.get("canteen_id") == "*"
            or candidate.canteen_id == "*"
        )
        if not same_canteen:
            continue
        probe_windows.append(
            MealFlightWindow(
                flight_id=str(exp["exp_id"]),
                meal_slot=f"{candidate.layer_id}:{candidate.canteen_id}",
                window_start=str(exp["window_start"]),
                window_end=str(exp["window_end"]),
                version=int(exp.get("version", 1)),
            )
        )
    return ingress_service.check_window_overlaps(probe_windows)


def build_rules_from_experiments(experiments: Sequence[dict[str, Any]]) -> list[OrthoLayerRule]:
    """Convert active WAL experiments into OrthoLayerRule objects for slot arbitration."""
    rules: list[OrthoLayerRule] = []
    for exp in experiments:
        if exp.get("status") not in {"ACTIVE", "ROLLED_BACK"}:
            continue
        if exp.get("status") == "ROLLED_BACK":
            variants = (VariantWeightSpec("control_baseline", 1.0),)
            traffic = 1.0
        else:
            variants = tuple(
                VariantWeightSpec(str(v["variant_id"]), float(v.get("weight", 1.0)))
                for v in (exp.get("variants") or ())
            )
            if not variants:
                variants = (VariantWeightSpec("control_baseline", 1.0),)
            traffic = float(exp.get("traffic_pct", 1.0))
        rules.append(
            OrthoLayerRule(
                rule_id=f"rule_{exp['exp_id']}",
                exp_id=str(exp["exp_id"]),
                layer_id=str(exp["layer_id"]),
                domain_type=str(exp.get("domain_type", "orthogonal_layer")),
                canteen_id=str(exp.get("canteen_id", "*")),
                variants=variants,
                traffic_pct=traffic,
                dietary_tags=tuple(exp.get("dietary_tags") or ()),
            )
        )
    return rules


def propagate_config_invalidation(
    cache_registry: StageCacheRegistry,
    ortho_service: OrthoSlotService,
    breaker_service: WasteBreakerService,
    active_config_hash: str,
) -> dict[str, int]:
    """Invalidate downstream caches in meal_ortho_slots, waste_breaker, and meal_ab_ledger."""
    ortho_removed = ortho_service.invalidate_cache(active_config_hash)
    breaker_removed = breaker_service.invalidate_cache(active_config_hash)
    ledger_removed = cache_registry.invalidate_for_config("meal_ab_ledger", active_config_hash)
    return {
        "meal_ortho_slots": ortho_removed,
        "waste_breaker": breaker_removed,
        "meal_ab_ledger": ledger_removed,
    }


class ExperimentRegistryEngine:
    """Coordinates SQLite WAL optimistic writes with overlap validation and config hash propagation."""

    def __init__(
        self,
        store: MealWalStore,
        cache_registry: StageCacheRegistry,
        ingress_service: CanteenIngressService,
        ortho_service: OrthoSlotService,
        breaker_service: WasteBreakerService,
    ) -> None:
        self.store = store
        self.cache_registry = cache_registry
        self.ingress_service = ingress_service
        self.ortho_service = ortho_service
        self.breaker_service = breaker_service

    def compute_cluster_config_hash(self) -> str:
        experiments = self.store.list_experiments()
        policy_snapshot = {
            "experiments": [
                {
                    "exp_id": e["exp_id"],
                    "version": e["version"],
                    "status": e["status"],
                    "layer_id": e["layer_id"],
                    "traffic_pct": e["traffic_pct"],
                    "variants": e.get("variants", []),
                    "window_start": e["window_start"],
                    "window_end": e["window_end"],
                }
                for e in experiments
            ],
            "breaker_policy": self.breaker_service.policy.to_dict(),
        }
        return compute_config_hash(policy_snapshot)

    def publish(self, spec: ExperimentSpec, reject_on_overlap: bool = True) -> PublishOutcome:
        if not spec.exp_id.strip():
            raise MealRequestValidationError("EMPTY_EXP_ID", "Experiment exp_id must be non-empty.")
        if spec.traffic_pct < 0.0 or spec.traffic_pct > 1.0:
            raise MealRequestValidationError(
                "INVALID_TRAFFIC_PCT",
                f"traffic_pct must be in [0.0, 1.0], got {spec.traffic_pct}.",
            )

        existing = self.store.list_experiments()
        overlaps = detect_experiment_window_overlaps(spec, existing, self.ingress_service)
        if overlaps and reject_on_overlap:
            raise EffectiveWindowConflictError(spec.exp_id, overlaps)

        next_hash = compute_config_hash(
            {
                "spec": spec.to_dict(),
                "breaker_policy": self.breaker_service.policy.to_dict(),
            }
        )
        stored = self.store.upsert_experiment_optimistic(
            exp_id=spec.exp_id,
            layer_id=spec.layer_id,
            domain_type=spec.domain_type,
            canteen_id=spec.canteen_id,
            expected_version=spec.expected_version,
            status="ACTIVE",
            traffic_pct=spec.traffic_pct,
            window_start=spec.window_start,
            window_end=spec.window_end,
            config_hash=next_hash,
            payload=spec.to_dict(),
        )
        cluster_hash = self.compute_cluster_config_hash()
        invalidated = propagate_config_invalidation(
            cache_registry=self.cache_registry,
            ortho_service=self.ortho_service,
            breaker_service=self.breaker_service,
            active_config_hash=cluster_hash,
        )
        return PublishOutcome(
            exp_id=spec.exp_id,
            version=int(stored["version"]),
            status=str(stored["status"]),
            config_hash=cluster_hash,
            invalidated_stages=invalidated,
            window_conflicts=tuple(overlaps),
            experiment=stored,
        )

    def rollback(
        self,
        exp_id: str,
        expected_version: int,
        reason: str = "MANUAL_OR_GUARD_ROLLBACK",
        waste_rate: float = 0.0,
        srm_p_value: float = 1.0,
        voucher: RollbackVoucher | None = None,
    ) -> RollbackOutcome:
        current = self.store.get_experiment(exp_id)
        if current is None:
            raise MealRequestValidationError("EXPERIMENT_NOT_FOUND", f"Experiment '{exp_id}' does not exist.")

        rollback_payload = dict(current)
        rollback_payload["variants"] = [{"variant_id": "control_baseline", "weight": 1.0}]
        rollback_payload["traffic_pct"] = 1.0
        rollback_payload["rollback_reason"] = reason
        next_hash = compute_config_hash(
            {
                "rollback": rollback_payload,
                "breaker_policy": self.breaker_service.policy.to_dict(),
            }
        )
        updated = self.store.upsert_experiment_optimistic(
            exp_id=exp_id,
            layer_id=str(current["layer_id"]),
            domain_type=str(current.get("domain_type", "orthogonal_layer")),
            canteen_id=str(current.get("canteen_id", "*")),
            expected_version=expected_version,
            status="ROLLED_BACK",
            traffic_pct=1.0,
            window_start=str(current["window_start"]),
            window_end=str(current["window_end"]),
            config_hash=next_hash,
            payload=rollback_payload,
        )
        cluster_hash = self.compute_cluster_config_hash()
        invalidated = propagate_config_invalidation(
            cache_registry=self.cache_registry,
            ortho_service=self.ortho_service,
            breaker_service=self.breaker_service,
            active_config_hash=cluster_hash,
        )

        if voucher is None:
            voucher_obj = RollbackVoucher(
                voucher_id=f"VCH-{exp_id}-{cluster_hash[:8]}-v{expected_version}t{updated['version']}",
                exp_id=exp_id,
                from_version=expected_version,
                to_version=int(updated["version"]),
                trigger_reason=reason,
                breached_variants=(),
                waste_rate=round(float(waste_rate), 6),
                srm_p_value=round(float(srm_p_value), 8),
                fallback_variant="control_baseline",
                config_hash=cluster_hash,
                issued_at=_utc_now(),
            )
            voucher_dict = voucher_obj.to_dict()
        else:
            voucher_dict = voucher.to_dict()
            voucher_dict["config_hash"] = cluster_hash
            voucher_dict["from_version"] = expected_version
            voucher_dict["to_version"] = int(updated["version"])

        self.store.save_rollback_voucher(voucher_dict)
        return RollbackOutcome(
            exp_id=exp_id,
            from_version=expected_version,
            to_version=int(updated["version"]),
            status="ROLLED_BACK",
            config_hash=cluster_hash,
            invalidated_stages=invalidated,
            voucher=voucher_dict,
            experiment=updated,
        )
