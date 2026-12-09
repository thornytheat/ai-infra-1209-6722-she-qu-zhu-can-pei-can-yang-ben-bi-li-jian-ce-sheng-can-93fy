"""Service facade for experiment publishing, optimistic-lock rollbacks, and active policy routing."""

from __future__ import annotations

from typing import Any, Sequence

from elder_meal_ab.canteen_req_in.contracts import MealFlightWindow, MealIngressVerdict
from elder_meal_ab.canteen_req_in.service import CanteenIngressService
from elder_meal_ab.core.meal_wal_store import MealWalStore, StageCacheRegistry
from elder_meal_ab.meal_exp_hub.contracts import (
    ExperimentSpec,
    PublishOutcome,
    RollbackOutcome,
)
from elder_meal_ab.meal_exp_hub.experiment_registry import (
    ExperimentRegistryEngine,
    build_rules_from_experiments,
    propagate_config_invalidation,
)
from elder_meal_ab.meal_ortho_slots.contracts import LayerTopologyNode, SlotAllocationVerdict
from elder_meal_ab.meal_ortho_slots.service import OrthoSlotService
from elder_meal_ab.waste_breaker.contracts import BreakerPolicy, RollbackVoucher
from elder_meal_ab.waste_breaker.service import WasteBreakerService


class MealExpHubService:
    """Central coordinator for experiment lifecycle, config-hash propagation, and policy routing."""

    def __init__(
        self,
        store: MealWalStore,
        cache_registry: StageCacheRegistry | None = None,
        ingress_service: CanteenIngressService | None = None,
        ortho_service: OrthoSlotService | None = None,
        breaker_service: WasteBreakerService | None = None,
    ) -> None:
        self.store = store
        self.cache_registry = cache_registry or StageCacheRegistry(store=store)
        self.ingress_service = ingress_service or CanteenIngressService()
        self.ortho_service = ortho_service or OrthoSlotService(cache_registry=self.cache_registry)
        self.breaker_service = breaker_service or WasteBreakerService(cache_registry=self.cache_registry)
        self._engine = ExperimentRegistryEngine(
            store=self.store,
            cache_registry=self.cache_registry,
            ingress_service=self.ingress_service,
            ortho_service=self.ortho_service,
            breaker_service=self.breaker_service,
        )

    def publish_experiment(self, payload: ExperimentSpec | dict[str, Any], reject_on_overlap: bool = True) -> PublishOutcome:
        """Publish or update an experiment under SQLite BEGIN IMMEDIATE optimistic locking."""
        spec = payload if isinstance(payload, ExperimentSpec) else ExperimentSpec(
            exp_id=str(payload.get("exp_id", "")),
            layer_id=str(payload.get("layer_id", "texture_adaptation")),
            domain_type=str(payload.get("domain_type", "orthogonal_layer")),
            canteen_id=str(payload.get("canteen_id", "*")),
            window_start=str(payload.get("window_start", "")),
            window_end=str(payload.get("window_end", "")),
            traffic_pct=float(payload.get("traffic_pct", 1.0)),
            variants=tuple(payload.get("variants") or ()),
            expected_version=int(payload.get("expected_version", 0)),
            dietary_tags=tuple(payload.get("dietary_tags") or ()),
        )
        return self._engine.publish(spec, reject_on_overlap=reject_on_overlap)

    def rollback_experiment(
        self,
        exp_id: str,
        expected_version: int,
        reason: str = "MANUAL_OR_GUARD_ROLLBACK",
        waste_rate: float = 0.0,
        srm_p_value: float = 1.0,
        voucher: RollbackVoucher | None = None,
    ) -> RollbackOutcome:
        """Roll back experiment to control baseline under optimistic locking and propagate cache invalidation."""
        return self._engine.rollback(
            exp_id=exp_id,
            expected_version=expected_version,
            reason=reason,
            waste_rate=waste_rate,
            srm_p_value=srm_p_value,
            voucher=voucher,
        )

    def update_breaker_policy_and_invalidate(self, new_policy: BreakerPolicy) -> dict[str, Any]:
        """Update guardrail policy and propagate config_hash invalidation across all downstream caches."""
        self.breaker_service.policy = new_policy
        self.breaker_service.srm_service.min_srm_p_value = float(new_policy.min_srm_p_value)
        cluster_hash = self._engine.compute_cluster_config_hash()
        invalidated = propagate_config_invalidation(
            cache_registry=self.cache_registry,
            ortho_service=self.ortho_service,
            breaker_service=self.breaker_service,
            active_config_hash=cluster_hash,
        )
        return {"config_hash": cluster_hash, "invalidated_stages": invalidated}

    def get_active_config_hash(self) -> str:
        return self._engine.compute_cluster_config_hash()

    def list_experiments(self, status: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_experiments(status=status)

    def route_request(
        self,
        request_payload: dict[str, Any],
        flight_windows: Sequence[MealFlightWindow] = (),
        topology: Sequence[LayerTopologyNode] = (),
    ) -> tuple[MealIngressVerdict, SlotAllocationVerdict]:
        """Run ingress bucketing and orthogonal slot arbitration against active WAL experiments."""
        ingress = self.ingress_service.process_request(request_payload, flight_windows=flight_windows)
        experiments = self.store.list_experiments()
        rules = build_rules_from_experiments(experiments)
        cluster_hash = self._engine.compute_cluster_config_hash()
        verdict = self.ortho_service.allocate_slot(
            ingress=ingress,
            rules=rules,
            topology=topology,
            active_config_hash=cluster_hash,
        )
        return ingress, verdict
