"""Pure-stdlib ThreadingHTTPServer API for elder_meal_ab orthogonal routing and waste circuit breaking."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from elder_meal_ab.canteen_req_in.contracts import MealRequestValidationError
from elder_meal_ab.cli import ElderMealRuntime
from elder_meal_ab.core.meal_wal_store import StaleVersionConflictError
from elder_meal_ab.meal_ab_ledger.contracts import ConfigHashMismatchError
from elder_meal_ab.meal_exp_hub.contracts import EffectiveWindowConflictError
from elder_meal_ab.meal_ortho_slots.contracts import LayerCycleError, QuotaConservationError
from elder_meal_ab.meal_srm_guard.contracts import SrmValidationError
from elder_meal_ab.meal_uplift_eval.contracts import UpliftEvalError

ROUTE_INDEX: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service health, WAL mode, and active config_hash"},
    {"method": "GET", "path": "/routes", "description": "Available API endpoint catalog"},
    {"method": "POST", "path": "/api/meal/route", "description": "Deterministic orthogonal routing & OOD uplift check"},
    {"method": "POST", "path": "/api/meal/guard/eval", "description": "SRM + Welford plate-waste guardrail evaluation"},
    {"method": "POST", "path": "/api/meal/exp/publish", "description": "Optimistic-locked experiment publish"},
    {"method": "POST", "path": "/api/meal/exp/rollback", "description": "Optimistic-locked experiment rollback & voucher"},
    {"method": "GET", "path": "/api/meal/ledger", "description": "Config-hash-bound verdicts and rollback vouchers"},
]

DOMAIN_EXCEPTIONS = (
    MealRequestValidationError,
    LayerCycleError,
    QuotaConservationError,
    SrmValidationError,
    UpliftEvalError,
    EffectiveWindowConflictError,
    StaleVersionConflictError,
    ConfigHashMismatchError,
    ValueError,
    TypeError,
)


class ElderMealHttpHandler(BaseHTTPRequestHandler):
    """HTTP request handler delegating routes to shared ElderMealRuntime."""

    runtime: ElderMealRuntime

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_error_json(self, status: int, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        self._send_json(status, {"error": {"code": code, "message": message, "detail": detail or {}}})

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise MealRequestValidationError("INVALID_CONTENT_LENGTH", "Content-Length must be an integer.") from exc
        if length <= 0:
            raise MealRequestValidationError("EMPTY_REQUEST_BODY", "Request body must not be empty.")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MealRequestValidationError("MALFORMED_JSON", f"Malformed JSON payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise MealRequestValidationError("INVALID_JSON_OBJECT", "JSON payload root must be an object.")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "elder_meal_ab",
                    "journal_mode": self.runtime.store.get_journal_mode(),
                    "config_hash": self.runtime.exp_hub.get_active_config_hash(),
                },
            )
            return
        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_INDEX})
            return
        if path == "/api/meal/ledger":
            qs = parse_qs(parsed.query)
            try:
                limit = int((qs.get("limit") or ["100"])[0])
            except ValueError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_LIMIT_PARAM", "Query parameter 'limit' must be integer.")
                return
            self._send_json(HTTPStatus.OK, self.runtime.get_ledger(limit=limit))
            return
        self._send_error_json(HTTPStatus.NOT_FOUND, "ROUTE_NOT_FOUND", f"Unknown GET route: {path}")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            payload = self._read_json_body()
            if path == "/api/meal/route":
                result = self.runtime.route_meal(payload)
            elif path == "/api/meal/guard/eval":
                result = self.runtime.evaluate_guard(payload)
            elif path == "/api/meal/exp/publish":
                result = self.runtime.publish_experiment(payload)
            elif path == "/api/meal/exp/rollback":
                result = self.runtime.rollback_experiment(payload)
            else:
                self._send_error_json(HTTPStatus.NOT_FOUND, "ROUTE_NOT_FOUND", f"Unknown POST route: {path}")
                return
            self._send_json(HTTPStatus.OK, result)
        except DOMAIN_EXCEPTIONS as exc:
            code = getattr(exc, "code", "INVALID_PAYLOAD")
            detail = getattr(exc, "detail", {})
            self._send_error_json(HTTPStatus.BAD_REQUEST, code, str(exc), detail)


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    runtime: ElderMealRuntime | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to the provided ElderMealRuntime."""
    rt = runtime or ElderMealRuntime()
    rt.seed_sample_experiments_if_empty()

    class BoundHandler(ElderMealHttpHandler):
        pass

    BoundHandler.runtime = rt
    return ThreadingHTTPServer((host, int(port)), BoundHandler)


def main() -> int:
    host = os.environ.get("EMA2_HOST", "0.0.0.0")
    port = int(os.environ.get("EMA2_PORT", "8000"))
    server = create_http_server(host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
