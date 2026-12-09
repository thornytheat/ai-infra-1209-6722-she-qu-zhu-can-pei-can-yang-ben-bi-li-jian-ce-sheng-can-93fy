"""SQLite WAL store with BEGIN IMMEDIATE optimistic version locking and config-hash cache invalidation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any


class StorePersistenceError(RuntimeError):
    """Base error for persistence and storage operations."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


class StaleVersionConflictError(StorePersistenceError):
    """Raised when an optimistic version check fails inside a BEGIN IMMEDIATE transaction."""

    def __init__(self, exp_id: str, expected_version: int, actual_version: int) -> None:
        super().__init__(
            code="STALE_EXP_VERSION",
            message=(
                f"Experiment '{exp_id}' expected version {expected_version}, "
                f"but current stored version is {actual_version}."
            ),
            detail={
                "exp_id": exp_id,
                "expected_version": expected_version,
                "actual_version": actual_version,
            },
        )
        self.exp_id = exp_id
        self.expected_version = expected_version
        self.actual_version = actual_version


@dataclass(frozen=True)
class PersistenceFallbackNotice:
    """Structured notice returned when target write path is unavailable and fallback is used."""

    degraded: bool
    target_path: str
    fallback_path: str | None
    error_code: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_for_json(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return _normalize_for_json(asdict(value))
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, dict):
        return {str(k): _normalize_for_json(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_json(item) for item in value]
    if isinstance(value, set):
        return sorted(_normalize_for_json(item) for item in value)
    if isinstance(value, float):
        return round(value, 12)
    return value


def canonical_json_dumps(payload: Any) -> str:
    """Serialize arbitrary structured config or records deterministically."""
    normalized = _normalize_for_json(payload)
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def compute_config_hash(config_payload: Any, code_version: str = "0.1.0") -> str:
    """Compute canonical SHA-256 hash over config payload and code version."""
    envelope = {"code_version": code_version, "config": config_payload}
    encoded = canonical_json_dumps(envelope).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(
    target_path: Path | str,
    payload: Any,
    fallback_dir: Path | str | None = None,
) -> PersistenceFallbackNotice:
    """Atomically write JSON via NamedTemporaryFile + fsync + os.replace with fallback notice."""
    target = Path(target_path)
    serialized = json.dumps(_normalize_for_json(payload), ensure_ascii=False, indent=2) + "\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        return PersistenceFallbackNotice(
            degraded=False,
            target_path=str(target),
            fallback_path=None,
            error_code="OK",
            reason="atomic_write_succeeded",
        )
    except OSError as exc:
        fb_base = Path(fallback_dir) if fallback_dir is not None else Path(tempfile.gettempdir()) / "elder_meal_ab_fallback"
        fb_target: Path | None = None
        try:
            fb_base.mkdir(parents=True, exist_ok=True)
            fb_target = fb_base / target.name
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(fb_base),
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as fb_handle:
                fb_tmp = Path(fb_handle.name)
                fb_handle.write(serialized)
                fb_handle.flush()
                os.fsync(fb_handle.fileno())
            os.replace(fb_tmp, fb_target)
        except OSError:
            fb_target = None
        return PersistenceFallbackNotice(
            degraded=True,
            target_path=str(target),
            fallback_path=str(fb_target) if fb_target is not None else None,
            error_code="READ_ONLY_OR_UNWRITABLE_PATH",
            reason=f"{type(exc).__name__}: {exc}",
        )


class StageCacheRegistry:
    """In-memory and SQLite-backed stage cache keyed by (stage_name, code_version, config_hash, upstream_digest)."""

    def __init__(self, store: MealWalStore | None = None, code_version: str = "0.1.0") -> None:
        self._store = store
        self._code_version = code_version
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._invalidations: list[dict[str, str]] = []

    @staticmethod
    def build_key(stage_name: str, code_version: str, config_hash: str, upstream_digest: str) -> str:
        raw = f"{stage_name}:{code_version}:{config_hash}:{upstream_digest}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def get(self, stage_name: str, config_hash: str, upstream_digest: str) -> Any | None:
        key = self.build_key(stage_name, self._code_version, config_hash, upstream_digest)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                if entry["config_hash"] == config_hash and entry["upstream_digest"] == upstream_digest:
                    return entry["value"]
                del self._entries[key]
        if self._store is not None:
            persisted = self._store.load_stage_cache(key, config_hash, upstream_digest)
            if persisted is not None:
                with self._lock:
                    self._entries[key] = {
                        "stage_name": stage_name,
                        "config_hash": config_hash,
                        "upstream_digest": upstream_digest,
                        "value": persisted,
                    }
                return persisted
        return None

    def put(self, stage_name: str, config_hash: str, upstream_digest: str, value: Any) -> str:
        key = self.build_key(stage_name, self._code_version, config_hash, upstream_digest)
        with self._lock:
            self._entries[key] = {
                "stage_name": stage_name,
                "config_hash": config_hash,
                "upstream_digest": upstream_digest,
                "value": value,
            }
        if self._store is not None:
            self._store.save_stage_cache(key, stage_name, config_hash, upstream_digest, value)
        return key

    def invalidate_for_config(self, stage_name: str, active_config_hash: str) -> int:
        removed = 0
        with self._lock:
            stale_keys = [
                k
                for k, v in self._entries.items()
                if v["stage_name"] == stage_name and v["config_hash"] != active_config_hash
            ]
            for k in stale_keys:
                del self._entries[k]
                removed += 1
            self._invalidations.append(
                {
                    "stage_name": stage_name,
                    "active_config_hash": active_config_hash,
                    "removed_in_memory": str(removed),
                    "timestamp": utc_now_iso(),
                }
            )
        if self._store is not None:
            removed += self._store.purge_stale_stage_cache(stage_name, active_config_hash)
        return removed

    def list_invalidations(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._invalidations)


class MealWalStore:
    """SQLite WAL persistence store for experiments, routing verdicts, rollback vouchers, and stage caches."""

    def __init__(self, db_path: Path | str, fallback_dir: Path | str | None = None) -> None:
        self.requested_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._is_memory = str(db_path) == ":memory:"
        self._mem_conn: sqlite3.Connection | None = None
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else Path(tempfile.gettempdir()) / "elder_meal_ab_wal"
        self._lock = threading.RLock()
        self.degraded_fallback: PersistenceFallbackNotice | None = None
        self.active_db_path = self._resolve_writable_db_path(self.requested_path)
        self._init_schema()

    def _resolve_writable_db_path(self, requested: Path) -> Path:
        if self._is_memory:
            return requested
        try:
            requested.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(requested), timeout=5.0, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.close()
            return requested
        except (OSError, sqlite3.Error) as exc:
            self.fallback_dir.mkdir(parents=True, exist_ok=True)
            fb_path = self.fallback_dir / requested.name
            self.degraded_fallback = PersistenceFallbackNotice(
                degraded=True,
                target_path=str(requested),
                fallback_path=str(fb_path),
                error_code="WAL_DB_PATH_FALLBACK",
                reason=f"{type(exc).__name__}: {exc}",
            )
            return fb_path

    def _connect(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._mem_conn is None:
                conn = sqlite3.connect(":memory:", timeout=5.0, isolation_level=None, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON;")
                self._mem_conn = conn
            return self._mem_conn
        conn = sqlite3.connect(str(self.active_db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _close_conn(self, conn: sqlite3.Connection) -> None:
        if not self._is_memory:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS meal_experiments (
                        exp_id TEXT PRIMARY KEY,
                        layer_id TEXT NOT NULL,
                        domain_type TEXT NOT NULL,
                        canteen_id TEXT NOT NULL,
                        version INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        traffic_pct REAL NOT NULL,
                        window_start TEXT NOT NULL,
                        window_end TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS meal_routing_verdicts (
                        verdict_id TEXT PRIMARY KEY,
                        request_id TEXT NOT NULL,
                        diner_hash TEXT NOT NULL,
                        canteen_id TEXT NOT NULL,
                        meal_slot TEXT NOT NULL,
                        exp_id TEXT NOT NULL,
                        layer_id TEXT NOT NULL,
                        bucket_id INTEGER NOT NULL,
                        variant_id TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        ood_rejected INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS waste_rollback_vouchers (
                        voucher_id TEXT PRIMARY KEY,
                        exp_id TEXT NOT NULL,
                        from_version INTEGER NOT NULL,
                        to_version INTEGER NOT NULL,
                        trigger_reason TEXT NOT NULL,
                        waste_rate REAL NOT NULL,
                        srm_p_value REAL NOT NULL,
                        fallback_variant TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        issued_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS stage_cache_entries (
                        cache_key TEXT PRIMARY KEY,
                        stage_name TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        upstream_digest TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
            finally:
                self._close_conn(conn)

    def get_journal_mode(self) -> str:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("PRAGMA journal_mode;").fetchone()
                return str(row[0]).lower() if row else "unknown"
            finally:
                self._close_conn(conn)

    def upsert_experiment_optimistic(
        self,
        exp_id: str,
        layer_id: str,
        domain_type: str,
        canteen_id: str,
        expected_version: int,
        status: str,
        traffic_pct: float,
        window_start: str,
        window_end: str,
        config_hash: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Insert or update an experiment under BEGIN IMMEDIATE with optimistic version locking."""
        now_ts = utc_now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT version FROM meal_experiments WHERE exp_id = ?;",
                    (exp_id,),
                ).fetchone()
                current_version = int(row["version"]) if row is not None else 0
                if current_version != expected_version:
                    conn.execute("ROLLBACK;")
                    raise StaleVersionConflictError(
                        exp_id=exp_id,
                        expected_version=expected_version,
                        actual_version=current_version,
                    )
                next_version = current_version + 1
                enriched_payload = dict(payload)
                enriched_payload["version"] = next_version
                enriched_payload["status"] = status
                enriched_payload["config_hash"] = config_hash
                enriched_payload["updated_at"] = now_ts
                payload_json = canonical_json_dumps(enriched_payload)
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO meal_experiments (
                            exp_id, layer_id, domain_type, canteen_id, version,
                            status, traffic_pct, window_start, window_end,
                            config_hash, payload_json, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            exp_id,
                            layer_id,
                            domain_type,
                            canteen_id,
                            next_version,
                            status,
                            float(traffic_pct),
                            window_start,
                            window_end,
                            config_hash,
                            payload_json,
                            now_ts,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE meal_experiments
                        SET layer_id = ?, domain_type = ?, canteen_id = ?, version = ?,
                            status = ?, traffic_pct = ?, window_start = ?, window_end = ?,
                            config_hash = ?, payload_json = ?, updated_at = ?
                        WHERE exp_id = ?;
                        """,
                        (
                            layer_id,
                            domain_type,
                            canteen_id,
                            next_version,
                            status,
                            float(traffic_pct),
                            window_start,
                            window_end,
                            config_hash,
                            payload_json,
                            now_ts,
                            exp_id,
                        ),
                    )
                conn.execute("COMMIT;")
                return enriched_payload
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                self._close_conn(conn)

    def get_experiment(self, exp_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT payload_json FROM meal_experiments WHERE exp_id = ?;",
                    (exp_id,),
                ).fetchone()
                if row is None:
                    return None
                return json.loads(row["payload_json"])
            finally:
                self._close_conn(conn)

    def list_experiments(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if status is None:
                    rows = conn.execute("SELECT payload_json FROM meal_experiments ORDER BY exp_id ASC;").fetchall()
                else:
                    rows = conn.execute(
                        "SELECT payload_json FROM meal_experiments WHERE status = ? ORDER BY exp_id ASC;",
                        (status,),
                    ).fetchall()
                return [json.loads(r["payload_json"]) for r in rows]
            finally:
                self._close_conn(conn)

    def save_routing_verdict(self, verdict: dict[str, Any]) -> None:
        now_ts = verdict.get("created_at") or utc_now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO meal_routing_verdicts (
                        verdict_id, request_id, diner_hash, canteen_id, meal_slot,
                        exp_id, layer_id, bucket_id, variant_id, config_hash,
                        ood_rejected, created_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(verdict["verdict_id"]),
                        str(verdict["request_id"]),
                        str(verdict["diner_hash"]),
                        str(verdict["canteen_id"]),
                        str(verdict["meal_slot"]),
                        str(verdict["exp_id"]),
                        str(verdict["layer_id"]),
                        int(verdict["bucket_id"]),
                        str(verdict["assigned_variant"]),
                        str(verdict["config_hash"]),
                        1 if verdict.get("ood_rejected") else 0,
                        now_ts,
                        canonical_json_dumps(verdict),
                    ),
                )
                conn.execute("COMMIT;")
            finally:
                self._close_conn(conn)

    def list_routing_verdicts(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT payload_json FROM meal_routing_verdicts ORDER BY created_at DESC, verdict_id ASC LIMIT ?;",
                    (int(limit),),
                ).fetchall()
                return [json.loads(r["payload_json"]) for r in rows]
            finally:
                self._close_conn(conn)

    def save_rollback_voucher(self, voucher: dict[str, Any]) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO waste_rollback_vouchers (
                        voucher_id, exp_id, from_version, to_version, trigger_reason,
                        waste_rate, srm_p_value, fallback_variant, config_hash,
                        issued_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(voucher["voucher_id"]),
                        str(voucher["exp_id"]),
                        int(voucher["from_version"]),
                        int(voucher["to_version"]),
                        str(voucher["trigger_reason"]),
                        float(voucher["waste_rate"]),
                        float(voucher["srm_p_value"]),
                        str(voucher["fallback_variant"]),
                        str(voucher["config_hash"]),
                        str(voucher["issued_at"]),
                        canonical_json_dumps(voucher),
                    ),
                )
                conn.execute("COMMIT;")
            finally:
                self._close_conn(conn)

    def list_rollback_vouchers(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT payload_json FROM waste_rollback_vouchers ORDER BY issued_at DESC, voucher_id ASC LIMIT ?;",
                    (int(limit),),
                ).fetchall()
                return [json.loads(r["payload_json"]) for r in rows]
            finally:
                self._close_conn(conn)

    def save_stage_cache(
        self,
        cache_key: str,
        stage_name: str,
        config_hash: str,
        upstream_digest: str,
        value: Any,
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO stage_cache_entries (
                        cache_key, stage_name, config_hash, upstream_digest, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (cache_key, stage_name, config_hash, upstream_digest, canonical_json_dumps(value), utc_now_iso()),
                )
                conn.execute("COMMIT;")
            finally:
                self._close_conn(conn)

    def load_stage_cache(self, cache_key: str, config_hash: str, upstream_digest: str) -> Any | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT payload_json FROM stage_cache_entries
                    WHERE cache_key = ? AND config_hash = ? AND upstream_digest = ?;
                    """,
                    (cache_key, config_hash, upstream_digest),
                ).fetchone()
                if row is None:
                    return None
                return json.loads(row["payload_json"])
            finally:
                self._close_conn(conn)

    def purge_stale_stage_cache(self, stage_name: str, active_config_hash: str) -> int:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute(
                    "DELETE FROM stage_cache_entries WHERE stage_name = ? AND config_hash != ?;",
                    (stage_name, active_config_hash),
                )
                conn.execute("COMMIT;")
                return int(cur.rowcount)
            finally:
                self._close_conn(conn)
