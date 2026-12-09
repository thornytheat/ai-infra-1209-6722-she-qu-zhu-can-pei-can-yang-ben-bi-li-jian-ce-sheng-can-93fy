"""Command-line interface and unified runtime orchestrator for elder_meal_ab."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from elder_meal_ab.canteen_req_in.contracts import (
    DietaryProfileRule,
    MealFlightWindow,
    MealRequestValidationError,
)
from elder_meal_ab.canteen_req_in.service import CanteenIngressService
from elder_meal_ab.core.meal_wal_store import (
    MealWalStore,
    StageCacheRegistry,
    StaleVersionConflictError,
)
from elder_meal_ab.meal_ab_ledger.contracts import ConfigHashMismatchError
from elder_meal_ab.meal_ab_ledger.service import MealAbLedgerService
from elder_meal_ab.meal_exp_hub.contracts import EffectiveWindowConflictError
from elder_meal_ab.meal_exp_hub.service import MealExpHubService
from elder_meal_ab.meal_ortho_slots.contracts import LayerCycleError, LayerTopologyNode
from elder_meal_ab.meal_ortho_slots.service import OrthoSlotService
from elder_meal_ab.meal_srm_guard.contracts import SrmValidationError
from elder_meal_ab.meal_srm_guard.service import MealSrmGuardService
from elder_meal_ab.meal_uplift_eval.contracts import UpliftEvalError
from elder_meal_ab.meal_uplift_eval.service import MealUpliftEvalService
from elder_meal_ab.waste_breaker.contracts import BreakerPolicy
from elder_meal_ab.waste_breaker.service import WasteBreakerService


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class ElderMealRuntime:
    """Unified orchestration layer binding all seven domain modules to a shared WAL store and cache."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        export_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        root = _default_project_root()
        self.config_dir = Path(config_dir or os.environ.get("EMA2_CONFIG_DIR") or (root / "configs"))
        self.sample_dir = Path(sample_dir or (root / "sample_data"))
        default_db = Path(tempfile.gettempdir()) / "elder_meal_ab" / "elder_meal_ab.sqlite3"
        self.db_path = Path(db_path or os.environ.get("EMA2_DB_PATH") or default_db)
        self.export_dir = Path(export_dir or os.environ.get("EMA2_EXPORT_DIR") or (self.db_path.parent / "exports"))

        ortho_cfg = _load_json_file(self.config_dir / "ortho_policy.json")
        guard_cfg = _load_json_file(self.config_dir / "waste_guardrails.json")

        layer_salts = {item["layer_id"]: item["salt"] for item in ortho_cfg.get("layers", [])}
        dietary_rules = {
            tag: DietaryProfileRule(
                dietary_tag=tag,
                max_sodium_mg=float(spec["max_sodium_mg"]),
                max_glycemic_load=float(spec["max_glycemic_load"]),
                allowed_textures=tuple(spec["texture_grades"]),
            )
            for tag, spec in (ortho_cfg.get("dietary_profiles") or {}).items()
        }
        self.topology: tuple[LayerTopologyNode, ...] = tuple(
            LayerTopologyNode(
                layer_id=item["layer_id"],
                salt=item["salt"],
                domain_type=item["domain_type"],
                depends_on=tuple(item.get("depends_on") or ()),
            )
            for item in ortho_cfg.get("layers", [])
        )
        self.bucket_total = int(ortho_cfg.get("bucket_total", 1000))
        self.breaker_policy = BreakerPolicy(
            max_plate_waste_rate=float(guard_cfg.get("max_plate_waste_rate", 0.22)),
            max_waste_delta_over_control=float(guard_cfg.get("max_waste_delta_over_control", 0.05)),
            max_dish_return_rate=float(guard_cfg.get("max_dish_return_rate", 0.10)),
            min_srm_p_value=float(guard_cfg.get("min_srm_p_value", 0.005)),
            min_sample_size_per_variant=int(guard_cfg.get("min_sample_size_per_variant", 20)),
            baseline_fallback_variant=str(guard_cfg.get("baseline_fallback_variant", "control_baseline")),
        )

        self.store = MealWalStore(self.db_path)
        self.cache_registry = StageCacheRegistry(
            store=self.store,
            code_version=str(guard_cfg.get("code_version", "0.1.0")),
        )
        self.ingress_service = CanteenIngressService(
            layer_salts=layer_salts,
            bucket_total=self.bucket_total,
            dietary_rules=dietary_rules,
        )
        self.ortho_service = OrthoSlotService(cache_registry=self.cache_registry, bucket_total=self.bucket_total)
        self.srm_service = MealSrmGuardService(
            min_srm_p_value=self.breaker_policy.min_srm_p_value,
            variance_eps=float(guard_cfg.get("variance_eps", 1e-9)),
        )
        self.breaker_service = WasteBreakerService(
            policy=self.breaker_policy,
            srm_service=self.srm_service,
            cache_registry=self.cache_registry,
        )
        self.uplift_service = MealUpliftEvalService(
            temperature=float(guard_cfg.get("temperature_calibration", 1.45)),
            energy_ood_threshold=float(guard_cfg.get("helmholtz_energy_ood_threshold", -1.25)),
            min_propensity_clip=float(guard_cfg.get("min_propensity_clip", 0.05)),
        )
        self.exp_hub = MealExpHubService(
            store=self.store,
            cache_registry=self.cache_registry,
            ingress_service=self.ingress_service,
            ortho_service=self.ortho_service,
            breaker_service=self.breaker_service,
        )
        self.ledger_service = MealAbLedgerService(store=self.store, cache_registry=self.cache_registry)

        self.default_flights: tuple[MealFlightWindow, ...] = self._load_default_flights()

    def _load_default_flights(self) -> tuple[MealFlightWindow, ...]:
        policy_file = self.sample_dir / "experiment_layer_policies.json"
        if not policy_file.is_file():
            return ()
        data = _load_json_file(policy_file)
        return tuple(
            MealFlightWindow(
                flight_id=item["flight_id"],
                meal_slot=item["meal_slot"],
                window_start=item["window_start"],
                window_end=item["window_end"],
            )
            for item in data.get("flight_windows", [])
        )

    def seed_sample_experiments_if_empty(self) -> list[dict[str, Any]]:
        if self.exp_hub.list_experiments():
            return self.exp_hub.list_experiments()
        policy_file = self.sample_dir / "experiment_layer_policies.json"
        if not policy_file.is_file():
            return []
        data = _load_json_file(policy_file)
        seeded: list[dict[str, Any]] = []
        for exp in data.get("experiments", []):
            outcome = self.exp_hub.publish_experiment(exp, reject_on_overlap=False)
            seeded.append(outcome.to_dict())
        return seeded

    def route_meal(self, payload: dict[str, Any], flights: tuple[MealFlightWindow, ...] | None = None) -> dict[str, Any]:
        flight_list = self.default_flights if flights is None else flights
        ingress, slot_verdict = self.exp_hub.route_request(
            request_payload=payload,
            flight_windows=flight_list,
            topology=self.topology,
        )
        uplift = self.uplift_service.evaluate_request_uplift(ingress=ingress, slot_verdict=slot_verdict)
        receipt = self.ledger_service.archive_routing_verdict(
            slot_verdict=slot_verdict,
            uplift_report=uplift,
            expected_config_hash=slot_verdict.config_hash,
        )
        return {
            "ingress": ingress.to_dict(),
            "slot_verdict": slot_verdict.to_dict(),
            "uplift": uplift.to_dict(),
            "receipt": receipt.to_dict(),
        }

    def evaluate_guard(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict) or not payload.get("exp_id"):
            raise MealRequestValidationError("EMPTY_EXP_ID", "Guard evaluation requires non-empty 'exp_id'.")
        exp_id = str(payload["exp_id"])
        variants = payload.get("variants") or []
        expected_ratios = payload.get("expected_ratios") or {}
        existing_exp = self.store.get_experiment(exp_id)
        current_version = int(existing_exp["version"]) if existing_exp is not None else int(payload.get("current_version", 1))
        cluster_hash = self.exp_hub.get_active_config_hash()

        breaker_eval = self.breaker_service.evaluate_telemetry(
            exp_id=exp_id,
            variants=variants,
            expected_ratios=expected_ratios,
            current_version=current_version,
            active_config_hash=cluster_hash,
        )
        rollback_outcome = None
        if breaker_eval.tripped and breaker_eval.voucher is not None:
            if existing_exp is not None and existing_exp.get("status") == "ACTIVE":
                rb = self.exp_hub.rollback_experiment(
                    exp_id=exp_id,
                    expected_version=current_version,
                    reason=breaker_eval.voucher.trigger_reason,
                    waste_rate=breaker_eval.worst_waste_rate,
                    srm_p_value=breaker_eval.srm_p_value,
                    voucher=breaker_eval.voucher,
                )
                rollback_outcome = rb.to_dict()
            else:
                self.ledger_service.archive_rollback_voucher(breaker_eval.voucher)

        return {
            "breaker_evaluation": breaker_eval.to_dict(),
            "rollback": rollback_outcome,
            "active_config_hash": self.exp_hub.get_active_config_hash(),
        }

    def publish_experiment(self, payload: dict[str, Any]) -> dict[str, Any]:
        reject_on_overlap = bool(payload.get("reject_on_overlap", True))
        outcome = self.exp_hub.publish_experiment(payload, reject_on_overlap=reject_on_overlap)
        return outcome.to_dict()

    def rollback_experiment(self, payload: dict[str, Any]) -> dict[str, Any]:
        exp_id = str(payload.get("exp_id", "")).strip()
        if not exp_id:
            raise MealRequestValidationError("EMPTY_EXP_ID", "Rollback requires 'exp_id'.")
        if "expected_version" not in payload:
            raise MealRequestValidationError("MISSING_EXPECTED_VERSION", "Rollback requires 'expected_version'.")
        outcome = self.exp_hub.rollback_experiment(
            exp_id=exp_id,
            expected_version=int(payload["expected_version"]),
            reason=str(payload.get("reason", "MANUAL_OPERATOR_ROLLBACK")),
        )
        return outcome.to_dict()

    def get_ledger(self, limit: int = 100) -> dict[str, Any]:
        active_hash = self.exp_hub.get_active_config_hash()
        snapshot = self.ledger_service.query_ledger(active_config_hash=active_hash, limit=limit)
        return snapshot.to_dict()

    def export_ledger(self, target_path: Path | str | None = None, limit: int = 100) -> dict[str, Any]:
        active_hash = self.exp_hub.get_active_config_hash()
        dest = Path(target_path) if target_path is not None else (self.export_dir / "ledger_snapshot.json")
        result = self.ledger_service.export_ledger(active_config_hash=active_hash, target_path=dest, limit=limit)
        return result.to_dict()

    def run_demo(self) -> dict[str, Any]:
        seeded = self.seed_sample_experiments_if_empty()
        reqs = _load_json_file(self.sample_dir / "canteen_meal_requests.json")
        telemetry = _load_json_file(self.sample_dir / "plate_waste_telemetry.json")
        routed = [self.route_meal(item) for item in reqs["normal_requests"]]
        guard_result = self.evaluate_guard(telemetry["healthy_batch"])
        ledger = self.get_ledger()
        export_res = self.export_ledger()
        return {
            "mode": "demo",
            "journal_mode": self.store.get_journal_mode(),
            "seeded_experiments": seeded,
            "routed_requests": routed,
            "guard_result": guard_result,
            "ledger_summary": {
                "verdict_count": ledger["verdict_count"],
                "voucher_count": ledger["voucher_count"],
                "active_config_hash": ledger["active_config_hash"],
            },
            "export": export_res,
        }

    def run_degraded(self) -> dict[str, Any]:
        self.seed_sample_experiments_if_empty()
        reqs = _load_json_file(self.sample_dir / "canteen_meal_requests.json")
        telemetry = _load_json_file(self.sample_dir / "plate_waste_telemetry.json")
        policies = _load_json_file(self.sample_dir / "experiment_layer_policies.json")

        degraded_routes = [self.route_meal(item) for item in reqs["degraded_requests"]]
        breach_guard = self.evaluate_guard(telemetry["degraded_breach_batch"])
        edge_guard = self.evaluate_guard(telemetry["degraded_numerical_edge_batch"])

        probe_windows = [
            MealFlightWindow(
                flight_id=w["flight_id"],
                meal_slot=w["meal_slot"],
                window_start=w["window_start"],
                window_end=w["window_end"],
            )
            for w in policies["overlapping_flight_probe"]
        ]
        overlap_conflicts = self.ingress_service.check_window_overlaps(probe_windows)

        stale_conflict_code = "NONE"
        try:
            self.exp_hub.rollback_experiment(exp_id="exp_soft_texture_v2", expected_version=0, reason="STALE_PROBE")
        except StaleVersionConflictError as exc:
            stale_conflict_code = exc.code

        return {
            "mode": "degraded",
            "degraded_routes": degraded_routes,
            "breach_guard": breach_guard,
            "numerical_edge_guard": edge_guard,
            "overlap_conflicts": overlap_conflicts,
            "stale_version_probe_code": stale_conflict_code,
            "ledger": self.get_ledger(),
        }


def _read_payload_arg(json_str: str | None, file_path: str | None) -> dict[str, Any]:
    if json_str:
        return json.loads(json_str)
    if file_path:
        return _load_json_file(Path(file_path))
    raise MealRequestValidationError("MISSING_INPUT_PAYLOAD", "Provide either --json or --file.")


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="elder_meal_ab", description="Elder meal orthogonal A/B and waste breaker CLI")
    parser.add_argument("--db-path", default=None, help="SQLite WAL file path")
    parser.add_argument("--config-dir", default=None, help="Config directory path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal end-to-end sample pipeline")
    sub.add_parser("degraded", help="Run degraded/edge-case sample pipeline")

    for cmd in ("route", "guard", "publish", "rollback"):
        sp = sub.add_parser(cmd, help=f"Execute {cmd} operation")
        sp.add_argument("--json", default=None, help="Inline JSON payload")
        sp.add_argument("--file", default=None, help="Path to JSON payload file")

    lp = sub.add_parser("ledger", help="Inspect and optionally export ledger")
    lp.add_argument("--limit", type=int, default=100)
    lp.add_argument("--export-path", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    runtime = ElderMealRuntime(db_path=args.db_path, config_dir=args.config_dir)

    try:
        if args.command == "demo":
            out = runtime.run_demo()
        elif args.command == "degraded":
            out = runtime.run_degraded()
        elif args.command == "route":
            runtime.seed_sample_experiments_if_empty()
            payload = _read_payload_arg(args.json, args.file)
            out = runtime.route_meal(payload)
        elif args.command == "guard":
            runtime.seed_sample_experiments_if_empty()
            payload = _read_payload_arg(args.json, args.file)
            out = runtime.evaluate_guard(payload)
        elif args.command == "publish":
            payload = _read_payload_arg(args.json, args.file)
            out = runtime.publish_experiment(payload)
        elif args.command == "rollback":
            payload = _read_payload_arg(args.json, args.file)
            out = runtime.rollback_experiment(payload)
        elif args.command == "ledger":
            out = runtime.get_ledger(limit=args.limit)
            if args.export_path:
                out["export"] = runtime.export_ledger(target_path=args.export_path, limit=args.limit)
        else:
            raise MealRequestValidationError("UNKNOWN_COMMAND", f"Unknown CLI command: {args.command}")
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except (
        MealRequestValidationError,
        LayerCycleError,
        SrmValidationError,
        UpliftEvalError,
        EffectiveWindowConflictError,
        StaleVersionConflictError,
        ConfigHashMismatchError,
        json.JSONDecodeError,
    ) as exc:
        err_code = getattr(exc, "code", "INVALID_INPUT")
        print(json.dumps({"error": {"code": err_code, "message": str(exc)}}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
