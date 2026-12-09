"""Max-shifted LogSumExp/Softmax, Decimal probability unity, temperature ECE, and Helmholtz OOD."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_FLOOR, getcontext
from typing import Sequence

from elder_meal_ab.meal_uplift_eval.contracts import (
    DishCandidateScore,
    HelmholtzOodDecision,
    UpliftEvalError,
)


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) stably via max-value shift without overflow or underflow."""
    if not logits:
        raise UpliftEvalError("EMPTY_LOGITS", "Logits sequence must be non-empty.")
    for val in logits:
        if not math.isfinite(val):
            raise UpliftEvalError("NON_FINITE_LOGIT", f"Non-finite logit encountered: {val}")
    max_val = max(logits)
    shifted_sum = math.fsum(math.exp(x - max_val) for x in logits)
    return max_val + math.log(shifted_sum)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute temperature-scaled Softmax probabilities stably on arbitrary logit scales."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise UpliftEvalError("INVALID_TEMPERATURE", f"Temperature must be finite positive, got {temperature}.")
    scaled = [float(x) / float(temperature) for x in logits]
    lse = stable_logsumexp(scaled)
    probs = [math.exp(z - lse) for z in scaled]
    total = math.fsum(probs)
    if total <= 0.0 or not math.isfinite(total):
        raise UpliftEvalError("SOFTMAX_DEGENERACY", "Softmax sum degenerated.")
    return [p / total for p in probs]


def decimal_reference_softmax(logits: Sequence[float], temperature: float = 1.0, precision: int = 50) -> list[float]:
    """High-precision Decimal reference softmax (using shifted exponents) for numerical verification."""
    if temperature <= 0.0:
        raise UpliftEvalError("INVALID_TEMPERATURE", f"Temperature must be positive, got {temperature}.")
    ctx = getcontext()
    old_prec = ctx.prec
    try:
        ctx.prec = precision
        scaled = [Decimal(str(x)) / Decimal(str(temperature)) for x in logits]
        m = max(scaled)
        exps = [(z - m).exp() for z in scaled]
        total = sum(exps, Decimal(0))
        return [float(e / total) for e in exps]
    finally:
        ctx.prec = old_prec


def quantize_probabilities_unity(
    dish_ids: Sequence[str],
    probs: Sequence[float],
    quant_str: str = "0.000001",
) -> tuple[dict[str, Decimal], Decimal]:
    """Quantize probability vector with largest-remainder adjustment so Decimal sum equals 1.000000."""
    if len(dish_ids) != len(probs) or not dish_ids:
        raise UpliftEvalError("PROBABILITY_ALIGNMENT_ERROR", "Dish IDs and probabilities must be aligned and non-empty.")
    unit = Decimal(quant_str)
    scale = int(Decimal("1") / unit)
    raw_dec = [Decimal(str(max(0.0, p))) for p in probs]
    raw_sum = sum(raw_dec, Decimal(0))
    if raw_sum <= Decimal(0):
        raise UpliftEvalError("ZERO_PROBABILITY_MASS", "Total probability mass must be positive.")
    norm_dec = [d / raw_sum for d in raw_dec]

    scaled = [d * Decimal(scale) for d in norm_dec]
    floors = [int(s.to_integral_value(rounding=ROUND_FLOOR)) for s in scaled]
    remainders = [s - Decimal(f) for s, f in zip(scaled, floors)]
    deficit = scale - sum(floors)
    ranked_indices = sorted(range(len(dish_ids)), key=lambda idx: (-remainders[idx], dish_ids[idx]))
    for idx_pos in range(deficit):
        floors[ranked_indices[idx_pos % len(ranked_indices)]] += 1

    quantized = {did: Decimal(f) * unit for did, f in zip(dish_ids, floors)}
    total_sum = sum(quantized.values(), Decimal(0))
    return quantized, total_sum


def compute_helmholtz_free_energy(
    logits: Sequence[float],
    temperature: float = 1.0,
    ood_threshold: float = -1.25,
) -> HelmholtzOodDecision:
    """Compute Helmholtz free energy E(x) = -T * logsumexp(z / T) and reject OOD above threshold."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise UpliftEvalError("INVALID_TEMPERATURE", f"Temperature must be positive, got {temperature}.")
    scaled = [float(z) / float(temperature) for z in logits]
    lse = stable_logsumexp(scaled)
    free_energy = -float(temperature) * lse
    rejected = free_energy > float(ood_threshold)
    reason = "HELMHOLTZ_ENERGY_OOD" if rejected else "IN_DISTRIBUTION_OK"
    return HelmholtzOodDecision(
        free_energy=round(free_energy, 6),
        threshold=float(ood_threshold),
        ood_rejected=rejected,
        reason_code=reason,
    )


def compute_expected_calibration_error(
    confidences: Sequence[float],
    outcomes: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) across equal-width [0, 1] confidence bins."""
    if len(confidences) != len(outcomes) or not confidences:
        raise UpliftEvalError("INVALID_ECE_INPUT", "Confidences and outcomes must be non-empty and equal length.")
    total = len(confidences)
    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        indices = [
            i
            for i, conf in enumerate(confidences)
            if (low <= conf < high) or (b == num_bins - 1 and conf == 1.0)
        ]
        if not indices:
            continue
        avg_conf = sum(confidences[i] for i in indices) / len(indices)
        avg_acc = sum(outcomes[i] for i in indices) / len(indices)
        ece += (len(indices) / total) * abs(avg_acc - avg_conf)
    return round(ece, 6)


def compute_ips_clipped_waste_uplift(
    candidates: Sequence[DishCandidateScore],
    probs: Sequence[float],
    min_propensity_clip: float = 0.05,
    baseline_waste: float = 0.12,
) -> tuple[float, float]:
    """Estimate IPS-clipped expected waste rate and net waste-reduction uplift over baseline."""
    if not candidates:
        return baseline_waste, 0.0
    clip = max(1e-4, float(min_propensity_clip))
    weighted_waste = 0.0
    norm_weight = 0.0
    for cand, p in zip(candidates, probs):
        clipped_prop = max(clip, float(cand.propensity))
        iw = p / clipped_prop
        weighted_waste += iw * float(cand.expected_waste)
        norm_weight += iw
    ips_waste = weighted_waste / norm_weight if norm_weight > 0.0 else baseline_waste
    uplift = baseline_waste - ips_waste
    return round(ips_waste, 6), round(uplift, 6)
