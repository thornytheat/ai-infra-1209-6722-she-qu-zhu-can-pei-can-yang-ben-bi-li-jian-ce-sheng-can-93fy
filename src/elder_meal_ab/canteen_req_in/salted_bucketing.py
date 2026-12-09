"""Deterministic SHA-256 salted bucketing, UTC half-open interval logic, and dietary OOD checks."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone
from typing import Iterable, Sequence

from elder_meal_ab.canteen_req_in.contracts import (
    DietaryProfileRule,
    MealFlightWindow,
    MealRecommendRequest,
    MealRequestValidationError,
    OodDietaryCheck,
    SaltedBucketAssignment,
    WindowOverlapConflict,
)

ALLOWED_MEAL_SLOTS = frozenset({"breakfast", "lunch", "dinner"})

DEFAULT_DIETARY_RULES: dict[str, DietaryProfileRule] = {
    "standard_balanced": DietaryProfileRule(
        dietary_tag="standard_balanced",
        max_sodium_mg=780.0,
        max_glycemic_load=28.0,
        allowed_textures=("regular", "soft"),
    ),
    "soft_low_sodium": DietaryProfileRule(
        dietary_tag="soft_low_sodium",
        max_sodium_mg=450.0,
        max_glycemic_load=24.0,
        allowed_textures=("soft", "minced"),
    ),
    "diabetic_low_gi": DietaryProfileRule(
        dietary_tag="diabetic_low_gi",
        max_sodium_mg=600.0,
        max_glycemic_load=14.0,
        allowed_textures=("regular", "soft"),
    ),
    "purine_controlled": DietaryProfileRule(
        dietary_tag="purine_controlled",
        max_sodium_mg=650.0,
        max_glycemic_load=24.0,
        allowed_textures=("regular", "soft"),
    ),
    "dysphagia_puree": DietaryProfileRule(
        dietary_tag="dysphagia_puree",
        max_sodium_mg=500.0,
        max_glycemic_load=20.0,
        allowed_textures=("puree",),
    ),
}


def parse_utc_iso(timestamp: str, field_name: str = "timestamp") -> datetime:
    """Parse an ISO-8601 timestamp strictly requiring explicit timezone and normalizing to UTC."""
    if not isinstance(timestamp, str) or not timestamp.strip():
        raise MealRequestValidationError(
            code="EMPTY_TIMESTAMP",
            message=f"Field '{field_name}' must be a non-empty UTC ISO-8601 string.",
            detail={"field": field_name},
        )
    raw = timestamp.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise MealRequestValidationError(
            code="INVALID_TIMESTAMP_FORMAT",
            message=f"Field '{field_name}' is not a valid ISO-8601 timestamp: {timestamp}",
            detail={"field": field_name, "value": timestamp},
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise MealRequestValidationError(
            code="NAIVE_TIMESTAMP_FORBIDDEN",
            message=f"Field '{field_name}' must declare an explicit timezone offset or 'Z': {timestamp}",
            detail={"field": field_name, "value": timestamp},
        )
    return parsed.astimezone(timezone.utc)


def validate_half_open_window(window: MealFlightWindow) -> tuple[datetime, datetime]:
    """Validate strict half-open [start, end) interval semantics where start < end."""
    start_dt = parse_utc_iso(window.window_start, "window_start")
    end_dt = parse_utc_iso(window.window_end, "window_end")
    if start_dt >= end_dt:
        raise MealRequestValidationError(
            code="INVALID_MEAL_WINDOW",
            message=(
                f"Flight window '{window.flight_id}' violates strict half-open [start, end) "
                f"requirement: {window.window_start} >= {window.window_end}."
            ),
            detail={"flight_id": window.flight_id, "window_start": window.window_start, "window_end": window.window_end},
        )
    return start_dt, end_dt


def timestamp_in_half_open(ts: datetime, start_dt: datetime, end_dt: datetime) -> bool:
    """Return True iff start_dt <= ts < end_dt."""
    return start_dt <= ts < end_dt


def detect_window_overlaps(windows: Sequence[MealFlightWindow]) -> list[WindowOverlapConflict]:
    """Detect intersecting half-open [start, end) intervals sharing the same meal_slot."""
    parsed_items: list[tuple[MealFlightWindow, datetime, datetime]] = []
    for win in windows:
        s_dt, e_dt = validate_half_open_window(win)
        parsed_items.append((win, s_dt, e_dt))

    conflicts: list[WindowOverlapConflict] = []
    ordered = sorted(parsed_items, key=lambda item: (item[0].meal_slot, item[1], item[2], item[0].flight_id))
    for i in range(len(ordered)):
        left_w, l_start, l_end = ordered[i]
        for j in range(i + 1, len(ordered)):
            right_w, r_start, r_end = ordered[j]
            if right_w.meal_slot != left_w.meal_slot:
                break
            if r_start >= l_end:
                break
            if l_start < r_end and r_start < l_end:
                ov_start = max(l_start, r_start).strftime("%Y-%m-%dT%H:%M:%SZ")
                ov_end = min(l_end, r_end).strftime("%Y-%m-%dT%H:%M:%SZ")
                conflicts.append(
                    WindowOverlapConflict(
                        left_id=left_w.flight_id,
                        right_id=right_w.flight_id,
                        scope=left_w.meal_slot,
                        overlap_start=ov_start,
                        overlap_end=ov_end,
                    )
                )
    return conflicts


def resolve_active_flight(
    requested_at: str,
    meal_slot: str,
    windows: Sequence[MealFlightWindow],
) -> tuple[str | None, list[WindowOverlapConflict]]:
    """Resolve the matching flight under [start, end) semantics and report any window overlaps."""
    ts_dt = parse_utc_iso(requested_at, "requested_at")
    overlaps = detect_window_overlaps(windows)
    matched: list[MealFlightWindow] = []
    for win in windows:
        if win.meal_slot != meal_slot:
            continue
        s_dt, e_dt = validate_half_open_window(win)
        if timestamp_in_half_open(ts_dt, s_dt, e_dt):
            matched.append(win)
    if not matched:
        return None, overlaps
    matched.sort(key=lambda w: (-w.version, w.flight_id))
    return matched[0].flight_id, overlaps


def compute_diner_hash(diner_id: str, canteen_id: str) -> str:
    """Produce stable anonymized SHA-256 hex digest for an elder diner."""
    raw = f"elder_diner:{canteen_id}:{diner_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def compute_salted_bucket(
    diner_id: str,
    canteen_id: str,
    meal_slot: str,
    layer_id: str,
    salt: str,
    bucket_total: int = 1000,
) -> SaltedBucketAssignment:
    """Deterministically map (diner, canteen, slot, layer_salt) to [0, bucket_total)."""
    if bucket_total <= 0:
        raise MealRequestValidationError(
            code="INVALID_BUCKET_TOTAL",
            message=f"bucket_total must be positive, got {bucket_total}.",
            detail={"bucket_total": bucket_total},
        )
    if not salt.strip():
        raise MealRequestValidationError(
            code="INVALID_SALT_VERSION",
            message=f"Layer '{layer_id}' has empty salt.",
            detail={"layer_id": layer_id},
        )
    token = f"{salt}:{layer_id}:{diner_id}:{canteen_id}:{meal_slot}".encode("utf-8")
    digest = hashlib.sha256(token).digest()
    bucket_id = int.from_bytes(digest[:8], "big") % bucket_total
    return SaltedBucketAssignment(
        layer_id=layer_id,
        salt=salt,
        diner_hash=compute_diner_hash(diner_id, canteen_id),
        bucket_id=bucket_id,
        bucket_total=bucket_total,
    )


def evaluate_dietary_signal(
    request: MealRecommendRequest,
    rules: dict[str, DietaryProfileRule] | None = None,
) -> OodDietaryCheck:
    """Check elder nutritional bounds and return explicit OOD / clinical hold diagnostics."""
    rule_map = rules or DEFAULT_DIETARY_RULES
    rule = rule_map.get(request.dietary_tag)
    if rule is None:
        return OodDietaryCheck(
            is_ood=True,
            clinical_hold_required=True,
            violations=(f"UNKNOWN_DIETARY_TAG:{request.dietary_tag}",),
            z_score_max=9.99,
        )

    violations: list[str] = []
    if not math.isfinite(request.sodium_mg) or request.sodium_mg < 0.0:
        violations.append("INVALID_SODIUM_SIGNAL")
    elif request.sodium_mg > rule.max_sodium_mg:
        violations.append(f"SODIUM_EXCEEDS_LIMIT:{request.sodium_mg:.1f}>{rule.max_sodium_mg:.1f}")

    if not math.isfinite(request.glycemic_load) or request.glycemic_load < 0.0:
        violations.append("INVALID_GLYCEMIC_SIGNAL")
    elif request.glycemic_load > rule.max_glycemic_load:
        violations.append(f"GLYCEMIC_EXCEEDS_LIMIT:{request.glycemic_load:.1f}>{rule.max_glycemic_load:.1f}")

    if request.texture_grade not in rule.allowed_textures:
        violations.append(
            f"TEXTURE_INCOMPATIBLE:{request.texture_grade}_not_in_{','.join(rule.allowed_textures)}"
        )

    sodium_ratio = request.sodium_mg / max(rule.max_sodium_mg, 1.0)
    gi_ratio = request.glycemic_load / max(rule.max_glycemic_load, 1.0)
    z_score_max = max(0.0, (max(sodium_ratio, gi_ratio) - 0.75) * 4.0)
    is_ood = bool(violations) or z_score_max >= 3.0
    clinical_hold = bool(violations) or request.dietary_tag in {"soft_low_sodium", "dysphagia_puree"}
    return OodDietaryCheck(
        is_ood=is_ood,
        clinical_hold_required=clinical_hold,
        violations=tuple(violations),
        z_score_max=round(z_score_max, 6),
    )


def normalize_meal_request(payload: dict[str, object]) -> MealRecommendRequest:
    """Validate and construct a MealRecommendRequest from an untyped dictionary payload."""
    if not isinstance(payload, dict):
        raise MealRequestValidationError(
            code="INVALID_PAYLOAD_TYPE",
            message="Request payload must be a JSON object.",
        )
    request_id = str(payload.get("request_id", "")).strip()
    diner_id = str(payload.get("diner_id", "")).strip()
    canteen_id = str(payload.get("canteen_id", "")).strip()
    meal_slot = str(payload.get("meal_slot", "")).strip()
    requested_at = str(payload.get("requested_at", "")).strip()
    dietary_tag = str(payload.get("dietary_tag", "standard_balanced")).strip()
    texture_grade = str(payload.get("texture_grade", "regular")).strip()

    if not request_id:
        raise MealRequestValidationError("EMPTY_REQUEST_ID", "Field 'request_id' must be non-empty.")
    if not diner_id:
        raise MealRequestValidationError("EMPTY_DINER_ID", "Field 'diner_id' must be non-empty.")
    if not canteen_id:
        raise MealRequestValidationError("EMPTY_CANTEEN_ID", "Field 'canteen_id' must be non-empty.")
    if meal_slot not in ALLOWED_MEAL_SLOTS:
        raise MealRequestValidationError(
            "INVALID_MEAL_SLOT",
            f"Field 'meal_slot' must be one of {sorted(ALLOWED_MEAL_SLOTS)}, got '{meal_slot}'.",
            {"meal_slot": meal_slot},
        )
    parse_utc_iso(requested_at, "requested_at")

    try:
        sodium_mg = float(payload.get("sodium_mg", 450.0))
        glycemic_load = float(payload.get("glycemic_load", 18.0))
    except (TypeError, ValueError) as exc:
        raise MealRequestValidationError(
            "INVALID_NUTRITION_METRIC",
            "Fields 'sodium_mg' and 'glycemic_load' must be numeric.",
        ) from exc

    raw_candidates = payload.get("dish_candidates") or []
    if not isinstance(raw_candidates, Iterable) or isinstance(raw_candidates, (str, bytes, dict)):
        raise MealRequestValidationError("INVALID_DISH_CANDIDATES", "'dish_candidates' must be a list.")
    candidates = tuple(dict(item) for item in raw_candidates if isinstance(item, dict))

    return MealRecommendRequest(
        request_id=request_id,
        diner_id=diner_id,
        canteen_id=canteen_id,
        meal_slot=meal_slot,
        requested_at=requested_at,
        dietary_tag=dietary_tag,
        sodium_mg=sodium_mg,
        glycemic_load=glycemic_load,
        texture_grade=texture_grade,
        dish_candidates=candidates,
    )
