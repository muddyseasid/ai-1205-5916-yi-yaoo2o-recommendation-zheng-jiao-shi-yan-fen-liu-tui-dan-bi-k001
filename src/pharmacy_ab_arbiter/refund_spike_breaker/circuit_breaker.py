"""Refund-spike state machine and local-extremum-shifted Softmax probability calibrator."""

from __future__ import annotations

import math
from typing import Sequence

from .contracts import BreakerPolicyConfig, BreakerStateError


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute numerically stable Softmax by subtracting local maximum logit."""
    if not logits:
        raise BreakerStateError("logits sequence must not be empty")
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise BreakerStateError(f"temperature must be positive and finite, got {temperature}")
    scaled: list[float] = []
    for raw in logits:
        if not math.isfinite(raw):
            raise BreakerStateError(f"Non-finite logit encountered: {raw}")
        scaled.append(float(raw) / temperature)

    max_logit = max(scaled)
    exps = [math.exp(val - max_logit) for val in scaled]
    denom = sum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        uniform = 1.0 / len(scaled)
        return tuple(uniform for _ in scaled)
    probs = [val / denom for val in exps]
    return tuple(probs)


def compute_severity_logits(
    refund_delta: float,
    welford_z_score: float,
    is_srm_alert: bool,
    consecutive_spikes: int,
    policy: BreakerPolicyConfig,
) -> tuple[float, float, float]:
    """Map refund spike telemetry into [normal_logit, probation_logit, trip_logit]."""
    delta_ratio = min(max(0.0, refund_delta) / max(policy.trip_refund_delta, 1e-6), 3.0)
    z_ratio = min(max(0.0, welford_z_score) / max(policy.trip_z_score, 1e-6), 2.5)
    srm_penalty = 1.2 if is_srm_alert else 0.0
    streak_boost = 0.9 * max(0, consecutive_spikes - 1)

    normal_logit = 2.4 - 2.6 * delta_ratio - 0.8 * z_ratio - 0.6 * srm_penalty
    probation_logit = 0.5 + 2.0 * delta_ratio + 0.8 * z_ratio + 0.5 * srm_penalty
    trip_logit = -1.8 + 3.2 * delta_ratio + 0.9 * z_ratio + srm_penalty + streak_boost
    return (round(normal_logit, 6), round(probation_logit, 6), round(trip_logit, 6))


def advance_breaker_state(
    current_state: str,
    consecutive_spikes: int,
    cooldown_remaining: int,
    refund_delta: float,
    welford_z_score: float,
    trip_probability: float,
    has_traffic: bool,
    policy: BreakerPolicyConfig,
) -> tuple[str, int, int, bool, str]:
    """Execute one step of CLOSED -> PROBATION -> OPEN_TRIPPED -> HALF_OPEN state machine."""
    if not has_traffic:
        return current_state, consecutive_spikes, cooldown_remaining, False, "no_traffic_hold_state"

    is_warning_hit = (
        refund_delta >= policy.warning_refund_delta
        or (welford_z_score >= policy.warning_z_score and refund_delta >= policy.warning_refund_delta * 0.5)
    )
    is_severe_hit = (
        refund_delta >= policy.trip_refund_delta
        or (welford_z_score >= policy.trip_z_score and refund_delta >= policy.warning_refund_delta)
        or trip_probability >= policy.trip_probability_threshold
    )

    if current_state == "OPEN_TRIPPED":
        next_cooldown = max(0, cooldown_remaining - 1)
        if next_cooldown == 0 and not is_warning_hit:
            return "HALF_OPEN", 0, 0, False, "cooldown_elapsed_enter_half_open"
        return "OPEN_TRIPPED", consecutive_spikes, next_cooldown, False, "breaker_remains_open_tripped"

    if current_state == "HALF_OPEN":
        if is_warning_hit or is_severe_hit:
            return (
                "OPEN_TRIPPED",
                consecutive_spikes + 1,
                policy.cooldown_windows,
                True,
                "half_open_probe_failed_re_trip",
            )
        return "CLOSED", 0, 0, False, "half_open_probe_healthy_restored"

    # CLOSED or PROBATION
    if is_severe_hit or is_warning_hit:
        next_spikes = consecutive_spikes + 1
        immediate_severe = refund_delta >= policy.trip_refund_delta * 1.4
        sustained_spike = next_spikes >= policy.consecutive_spike_windows and (
            is_severe_hit or refund_delta >= policy.warning_refund_delta
        )
        if immediate_severe or sustained_spike:
            return (
                "OPEN_TRIPPED",
                next_spikes,
                policy.cooldown_windows,
                True,
                "refund_spike_exceeded_guardrail_trip_to_baseline",
            )
        return (
            "PROBATION",
            next_spikes,
            0,
            False,
            "elevated_refund_rate_entered_probation",
        )

    return "CLOSED", 0, 0, False, "refund_rate_within_guardrail"
