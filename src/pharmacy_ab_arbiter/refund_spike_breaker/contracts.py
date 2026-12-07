"""Public contracts for refund-spike circuit breaker evaluation and Softmax calibration."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class BreakerStateError(ValueError):
    """Raised when circuit-breaker thresholds or logits inputs are malformed."""


@dataclass(frozen=True, slots=True)
class BreakerPolicyConfig:
    """Threshold configuration governing refund-spike detection and circuit breaking."""

    baseline_refund_rate: float = 0.022
    warning_refund_delta: float = 0.015
    trip_refund_delta: float = 0.035
    warning_z_score: float = 2.33
    trip_z_score: float = 3.09
    consecutive_spike_windows: int = 2
    trip_probability_threshold: float = 0.65
    softmax_temperature: float = 1.0
    cooldown_windows: int = 3

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BreakerPolicyConfig":
        return cls(
            baseline_refund_rate=float(raw.get("baseline_refund_rate", 0.022)),
            warning_refund_delta=float(raw.get("warning_refund_delta", 0.015)),
            trip_refund_delta=float(raw.get("trip_refund_delta", 0.035)),
            warning_z_score=float(raw.get("warning_z_score", 2.33)),
            trip_z_score=float(raw.get("trip_z_score", 3.09)),
            consecutive_spike_windows=max(1, int(raw.get("consecutive_spike_windows", 2))),
            trip_probability_threshold=float(raw.get("trip_probability_threshold", 0.65)),
            softmax_temperature=max(1e-6, float(raw.get("softmax_temperature", 1.0))),
            cooldown_windows=max(1, int(raw.get("cooldown_windows", 3))),
        )


@dataclass(frozen=True, slots=True)
class BreakerEvaluationRequest:
    """Input telemetry window for evaluating refund-spike risk on an experiment."""

    experiment_id: str
    window_id: str
    bucket_observations: dict[str, dict[str, int]]
    historical_refund_rates: tuple[float, ...]
    alpha: float = 0.001
    window_seq: int = 1

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BreakerEvaluationRequest":
        return cls(
            experiment_id=str(raw["experiment_id"]),
            window_id=str(raw.get("window_id", "win-default")),
            bucket_observations={
                str(k): {
                    "exposed": int(v.get("exposed", 0)),
                    "orders": int(v.get("orders", 0)),
                    "refunds": int(v.get("refunds", 0)),
                    "clusters": int(v.get("clusters", 0)),
                }
                for k, v in raw["bucket_observations"].items()
            },
            historical_refund_rates=tuple(float(x) for x in raw.get("historical_refund_rates", ())),
            alpha=float(raw.get("alpha", 0.001)),
            window_seq=max(1, int(raw.get("window_seq", 1))),
        )


@dataclass(frozen=True, slots=True)
class BreakerStatusSnapshot:
    """Persisted or active circuit-breaker state for one experiment."""

    experiment_id: str
    breaker_state: str
    consecutive_spikes: int
    cooldown_remaining: int
    active_config_hash: str
    policy: BreakerPolicyConfig

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "breaker_state": self.breaker_state,
            "consecutive_spikes": self.consecutive_spikes,
            "cooldown_remaining": self.cooldown_remaining,
            "active_config_hash": self.active_config_hash,
            "policy": self.policy.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class BreakerDecision:
    """Complete guardrail and circuit-breaker decision produced for a telemetry window."""

    experiment_id: str
    window_id: str
    previous_state: str
    next_state: str
    triggered_rollback: bool
    offending_variant: str | None
    peak_refund_rate: float
    baseline_refund_rate: float
    refund_delta: float
    welford_z_score: float
    severity_logits: tuple[float, float, float]
    severity_probabilities: tuple[float, float, float]
    srm_status: str
    is_srm_alert: bool
    pre_config_hash: str
    post_config_hash: str
    post_state_version: int
    decision_reason: str
    srm_conclusion: str = "CONCLUSIVE"
    bucket_unit: str = "patient"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["severity_logits"] = list(self.severity_logits)
        data["severity_probabilities"] = list(self.severity_probabilities)
        return data
