"""End-to-end integration tests covering CLI, ThreadingHTTPServer API, sample_data, and cache propagation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from elder_meal_ab.cli import ElderMealRuntime
from elder_meal_ab.server import create_http_server
from elder_meal_ab.waste_breaker import BreakerPolicy


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "e2e.sqlite3"
        self.export_dir = Path(self.tmpdir.name) / "exports"
        self.runtime = ElderMealRuntime(db_path=self.db_path, export_dir=self.export_dir)
        self.server = create_http_server(host="127.0.0.1", port=0, runtime=self.runtime)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def test_http_healthz_and_routes_catalog(self) -> None:
        status_h, health = _http_json(f"http://127.0.0.1:{self.port}/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["journal_mode"], "wal")

        status_r, routes = _http_json(f"http://127.0.0.1:{self.port}/routes")
        self.assertEqual(status_r, 200)
        paths = {item["path"] for item in routes["routes"]}
        self.assertIn("/api/meal/route", paths)
        self.assertIn("/api/meal/guard/eval", paths)
        self.assertIn("/api/meal/exp/publish", paths)
        self.assertIn("/api/meal/exp/rollback", paths)
        self.assertIn("/api/meal/ledger", paths)

    def test_http_full_roundtrip_route_guard_trip_rollback_and_ledger(self) -> None:
        samples = json.loads((PROJECT_ROOT / "sample_data" / "canteen_meal_requests.json").read_text(encoding="utf-8"))
        telemetry = json.loads((PROJECT_ROOT / "sample_data" / "plate_waste_telemetry.json").read_text(encoding="utf-8"))

        status_route, routed = _http_json(
            f"http://127.0.0.1:{self.port}/api/meal/route",
            method="POST",
            payload=samples["normal_requests"][0],
        )
        self.assertEqual(status_route, 200)
        self.assertTrue(routed["uplift"]["unity_verified"])
        self.assertEqual(routed["slot_verdict"]["winning_domain_type"], "clinical_diet_hold")

        status_guard, guarded = _http_json(
            f"http://127.0.0.1:{self.port}/api/meal/guard/eval",
            method="POST",
            payload=telemetry["degraded_breach_batch"],
        )
        self.assertEqual(status_guard, 200)
        self.assertTrue(guarded["breaker_evaluation"]["tripped"])
        self.assertIsNotNone(guarded["rollback"])
        self.assertEqual(guarded["rollback"]["status"], "ROLLED_BACK")

        status_led, ledger = _http_json(f"http://127.0.0.1:{self.port}/api/meal/ledger")
        self.assertEqual(status_led, 200)
        self.assertGreaterEqual(ledger["verdict_count"], 1)
        self.assertGreaterEqual(ledger["voucher_count"], 1)

    def test_http_publish_rollback_and_malformed_400_responses(self) -> None:
        exp_payload = {
            "exp_id": "exp_http_pilot",
            "layer_id": "canteen_exclusive_pilot",
            "domain_type": "exclusive_canteen",
            "canteen_id": "canteen_jingan_02",
            "window_start": "2026-12-06T06:00:00Z",
            "window_end": "2026-12-06T14:00:00Z",
            "traffic_pct": 0.5,
            "variants": [{"variant_id": "control_baseline", "weight": 0.5}, {"variant_id": "pilot_soft", "weight": 0.5}],
            "expected_version": 0,
        }
        st_pub, pub = _http_json(f"http://127.0.0.1:{self.port}/api/meal/exp/publish", method="POST", payload=exp_payload)
        self.assertEqual(st_pub, 200)
        self.assertEqual(pub["version"], 1)

        # Stale rollback version -> HTTP 400 with STALE_EXP_VERSION
        st_stale, err_stale = _http_json(
            f"http://127.0.0.1:{self.port}/api/meal/exp/rollback",
            method="POST",
            payload={"exp_id": "exp_http_pilot", "expected_version": 0, "reason": "stale_test"},
        )
        self.assertEqual(st_stale, 400)
        self.assertEqual(err_stale["error"]["code"], "STALE_EXP_VERSION")

        # Valid rollback
        st_rb, rb = _http_json(
            f"http://127.0.0.1:{self.port}/api/meal/exp/rollback",
            method="POST",
            payload={"exp_id": "exp_http_pilot", "expected_version": 1, "reason": "manual_check"},
        )
        self.assertEqual(st_rb, 200)
        self.assertEqual(rb["to_version"], 2)

        # Malformed request payload -> HTTP 400
        st_bad, err_bad = _http_json(
            f"http://127.0.0.1:{self.port}/api/meal/route",
            method="POST",
            payload={"request_id": "bad", "diner_id": "", "canteen_id": "c1", "meal_slot": "lunch", "requested_at": "2026-12-06T12:00:00Z"},
        )
        self.assertEqual(st_bad, 400)
        self.assertEqual(err_bad["error"]["code"], "EMPTY_DINER_ID")

    def test_cli_demo_and_degraded_subcommands(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        cli_db = Path(self.tmpdir.name) / "cli_demo.sqlite3"
        demo_proc = subprocess.run(
            [sys.executable, "-m", "elder_meal_ab.cli", "--db-path", str(cli_db), "demo"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        demo_out = json.loads(demo_proc.stdout)
        self.assertEqual(demo_out["mode"], "demo")
        self.assertEqual(demo_out["journal_mode"], "wal")
        self.assertFalse(demo_out["guard_result"]["breaker_evaluation"]["tripped"])

        deg_db = Path(self.tmpdir.name) / "cli_deg.sqlite3"
        deg_proc = subprocess.run(
            [sys.executable, "-m", "elder_meal_ab.cli", "--db-path", str(deg_db), "degraded"],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        deg_out = json.loads(deg_proc.stdout)
        self.assertEqual(deg_out["mode"], "degraded")
        self.assertTrue(deg_out["breach_guard"]["breaker_evaluation"]["tripped"])
        self.assertEqual(deg_out["stale_version_probe_code"], "STALE_EXP_VERSION")
        self.assertEqual(len(deg_out["overlap_conflicts"]), 1)

    def test_cross_module_config_hash_propagation_invalidates_caches(self) -> None:
        rt = self.runtime
        samples = json.loads((PROJECT_ROOT / "sample_data" / "canteen_meal_requests.json").read_text(encoding="utf-8"))
        telemetry = json.loads((PROJECT_ROOT / "sample_data" / "plate_waste_telemetry.json").read_text(encoding="utf-8"))

        rt.route_meal(samples["normal_requests"][1])
        rt.evaluate_guard(telemetry["healthy_batch"])
        h1 = rt.exp_hub.get_active_config_hash()
        snap1 = rt.ledger_service.query_ledger(h1)
        self.assertFalse(snap1.cache_hit)
        self.assertTrue(rt.ledger_service.query_ledger(h1).cache_hit)

        prop = rt.exp_hub.update_breaker_policy_and_invalidate(BreakerPolicy(max_plate_waste_rate=0.16))
        h2 = prop["config_hash"]
        self.assertNotEqual(h1, h2)
        self.assertGreaterEqual(prop["invalidated_stages"]["meal_ortho_slots"], 1)
        self.assertGreaterEqual(prop["invalidated_stages"]["waste_breaker"], 1)
        self.assertGreaterEqual(prop["invalidated_stages"]["meal_ab_ledger"], 1)

        snap2 = rt.ledger_service.query_ledger(h2)
        self.assertFalse(snap2.cache_hit)
        self.assertEqual(snap2.active_config_hash, h2)

    def test_sample_degraded_extreme_logits_and_ood_routed_via_same_pipeline(self) -> None:
        samples = json.loads((PROJECT_ROOT / "sample_data" / "canteen_meal_requests.json").read_text(encoding="utf-8"))
        extreme_res = self.runtime.route_meal(samples["degraded_requests"][0])
        self.assertTrue(extreme_res["uplift"]["unity_verified"])
        self.assertFalse(extreme_res["uplift"]["helmholtz_ood"]["ood_rejected"])

        ood_res = self.runtime.route_meal(samples["degraded_requests"][1])
        self.assertTrue(ood_res["uplift"]["helmholtz_ood"]["ood_rejected"])
        self.assertEqual(ood_res["receipt"]["assigned_variant"], "control_baseline")


if __name__ == "__main__":
    unittest.main()
