"""Iterative Tarjan SCC cycle detection, priority arbitration, and largest-remainder quota allocation."""

from __future__ import annotations

import hashlib
from decimal import Decimal, ROUND_FLOOR
from typing import Sequence

from elder_meal_ab.meal_ortho_slots.contracts import (
    LayerCycleError,
    LayerTopologyNode,
    OrthoLayerRule,
    QuotaAllocationResult,
    QuotaConservationError,
    RuleConflictRecord,
    VariantWeightSpec,
)


def detect_layer_cycles_tarjan(nodes: Sequence[LayerTopologyNode]) -> list[str]:
    """Validate layer DAG using non-recursive Tarjan SCC + self-loop check, returning topological order."""
    adj: dict[str, list[str]] = {n.layer_id: sorted(n.depends_on) for n in nodes}
    for n in nodes:
        for dep in n.depends_on:
            adj.setdefault(dep, [])
            if dep == n.layer_id:
                raise LayerCycleError([n.layer_id, n.layer_id])

    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    scc_stack: list[str] = []
    sccs: list[list[str]] = []

    for start in sorted(adj):
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        scc_stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, child_idx = call_stack[-1]
            neighbors = adj[v]
            if child_idx < len(neighbors):
                call_stack[-1] = (v, child_idx + 1)
                w = neighbors[child_idx]
                if w not in indices:
                    indices[w] = index_counter
                    lowlink[w] = index_counter
                    index_counter += 1
                    scc_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                if lowlink[v] == indices[v]:
                    component: list[str] = []
                    while True:
                        member = scc_stack.pop()
                        on_stack.remove(member)
                        component.append(member)
                        if member == v:
                            break
                    if len(component) > 1:
                        ordered_cycle = list(reversed(component))
                        ordered_cycle.append(ordered_cycle[0])
                        raise LayerCycleError(ordered_cycle)
                    sccs.append(component)

    ordered: list[str] = []
    for comp in sccs:
        ordered.extend(comp)
    return ordered


def allocate_buckets_largest_remainder(
    layer_id: str,
    variants: Sequence[VariantWeightSpec],
    traffic_pct: float,
    bucket_total: int = 1000,
    baseline_variant: str = "control_baseline",
) -> QuotaAllocationResult:
    """Allocate integer bucket counts conserving exact bucket_total via Hamilton largest-remainder."""
    if bucket_total <= 0:
        raise QuotaConservationError(bucket_total, 0)
    clamped_traffic = max(0.0, min(1.0, float(traffic_pct)))
    active_buckets = int((Decimal(str(clamped_traffic)) * Decimal(bucket_total)).quantize(Decimal("1"), rounding=ROUND_FLOOR))

    if not variants or active_buckets == 0:
        return QuotaAllocationResult(
            layer_id=layer_id,
            bucket_total=bucket_total,
            allocations={baseline_variant: bucket_total},
            bucket_ranges={baseline_variant: (0, bucket_total)},
        )

    positive = [v for v in variants if v.weight > 0.0]
    if not positive:
        return QuotaAllocationResult(
            layer_id=layer_id,
            bucket_total=bucket_total,
            allocations={baseline_variant: bucket_total},
            bucket_ranges={baseline_variant: (0, bucket_total)},
        )

    total_w = sum(Decimal(str(v.weight)) for v in positive)
    exact_shares: list[tuple[str, Decimal, int, Decimal]] = []
    for v in sorted(positive, key=lambda item: item.variant_id):
        exact = (Decimal(str(v.weight)) / total_w) * Decimal(active_buckets)
        floored = int(exact.to_integral_value(rounding=ROUND_FLOOR))
        remainder = exact - Decimal(floored)
        exact_shares.append((v.variant_id, exact, floored, remainder))

    allocated: dict[str, int] = {vid: fl for vid, _, fl, _ in exact_shares}
    remaining = active_buckets - sum(allocated.values())
    ranked_remainders = sorted(exact_shares, key=lambda item: (-item[3], item[0]))
    for idx in range(remaining):
        vid = ranked_remainders[idx % len(ranked_remainders)][0]
        allocated[vid] += 1

    unallocated_holdout = bucket_total - sum(allocated.values())
    if unallocated_holdout > 0:
        allocated[baseline_variant] = allocated.get(baseline_variant, 0) + unallocated_holdout

    total_sum = sum(allocated.values())
    if total_sum != bucket_total:
        raise QuotaConservationError(bucket_total, total_sum)

    ranges: dict[str, tuple[int, int]] = {}
    cursor = 0
    for vid in sorted(allocated):
        count = allocated[vid]
        if count > 0:
            ranges[vid] = (cursor, cursor + count)
            cursor += count
    return QuotaAllocationResult(
        layer_id=layer_id,
        bucket_total=bucket_total,
        allocations=allocated,
        bucket_ranges=ranges,
    )


def match_applicable_rules(
    rules: Sequence[OrthoLayerRule],
    canteen_id: str,
    dietary_tag: str,
    clinical_hold_required: bool,
) -> list[OrthoLayerRule]:
    """Filter candidate rules applicable to the incoming canteen and dietary profile."""
    matched: list[OrthoLayerRule] = []
    for rule in rules:
        if rule.canteen_id not in ("*", canteen_id):
            continue
        if rule.dietary_tags and dietary_tag not in rule.dietary_tags:
            continue
        if rule.domain_type == "orthogonal_layer" and clinical_hold_required:
            # Clinical hold still allows collecting conflict record while higher-priority hold wins
            matched.append(rule)
            continue
        matched.append(rule)
    return matched


def arbitrate_rules_deterministic(
    rules: Sequence[OrthoLayerRule],
    canteen_id: str,
    dietary_tag: str,
    clinical_hold_required: bool,
) -> tuple[OrthoLayerRule, list[RuleConflictRecord]]:
    """Order-independent priority arbitration returning winner and shadowed conflict records."""
    candidates = match_applicable_rules(rules, canteen_id, dietary_tag, clinical_hold_required)
    if not candidates:
        fallback = OrthoLayerRule(
            rule_id="rule_system_baseline",
            exp_id="exp_system_baseline",
            layer_id="texture_adaptation",
            domain_type="baseline",
            canteen_id="*",
            variants=(VariantWeightSpec("control_baseline", 1.0),),
            traffic_pct=1.0,
        )
        return fallback, []

    ordered = sorted(
        candidates,
        key=lambda r: (-r.resolved_priority(), r.rule_id, r.exp_id),
    )
    winner = ordered[0]
    win_prio = winner.resolved_priority()
    conflicts: list[RuleConflictRecord] = []
    for loser in ordered[1:]:
        conflicts.append(
            RuleConflictRecord(
                winner_rule_id=winner.rule_id,
                winner_priority=win_prio,
                shadowed_rule_id=loser.rule_id,
                shadowed_exp_id=loser.exp_id,
                shadowed_domain_type=loser.domain_type,
                shadowed_priority=loser.resolved_priority(),
                reason=(
                    f"Shadowed by '{winner.rule_id}' ({winner.domain_type}, "
                    f"priority={win_prio} >= {loser.resolved_priority()})"
                ),
            )
        )
    return winner, conflicts


def assign_variant_from_bucket(bucket_id: int, quota: QuotaAllocationResult, default_variant: str = "control_baseline") -> str:
    """Resolve deterministic variant name for a salted bucket ID from largest-remainder ranges."""
    for variant_id in sorted(quota.bucket_ranges):
        low, high = quota.bucket_ranges[variant_id]
        if low <= bucket_id < high:
            return variant_id
    return default_variant


def build_verdict_id(request_id: str, exp_id: str, config_hash: str) -> str:
    """Build deterministic verdict identifier bound to request, experiment, and config hash."""
    digest = hashlib.sha256(f"{request_id}:{exp_id}:{config_hash}".encode("utf-8")).hexdigest()[:12]
    return f"VRD-{digest}"
