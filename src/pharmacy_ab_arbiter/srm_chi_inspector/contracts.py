"""Public contracts for SRM Chi-square inspection and Welford telemetry statistics."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class BucketObservation:
    """Observed exposure, order, and refund counts for one experiment variant bucket."""

    variant_id: str
    expected_bps: int
    exposed_count: int
    order_count: int
    refund_count: int
    refund_rate: float
    is_empty_bucket: bool
    cluster_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class WelfordSummary:
    """Numerically stable online mean, variance, and z-score summary."""

    sample_count: int
    mean: float
    population_variance: float
    sample_variance: float
    std_dev: float
    zero_variance: bool
    z_score: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SrmInspectionRequest:
    """Input payload for running SRM Chi-square inspection on a telemetry window.

    The skew check follows the layer's bucketing unit: patient-unit layers test
    exposed-request counts, while pharmacy-unit layers test distinct pharmacy
    (cluster) counts so a single large store doubling orders cannot trip the alarm.

    `window_seq` (1-based) lets the system decide when to conclude: while the
    effective unit count is below the minimum it returns KEEP_OBSERVING, but once
    `max_observe_windows` is reached it forces a low-power conclusion instead of
    blocking ramp-up indefinitely.
    """

    experiment_id: str
    window_id: str
    expected_bps_by_variant: dict[str, int]
    observed_by_variant: dict[str, dict[str, int]]
    alpha: float = 0.001
    min_sample_size: int = 30
    bucket_unit: str = "patient"
    window_seq: int = 1
    min_cluster_count: int = 8
    max_observe_windows: int = 3

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SrmInspectionRequest":
        bucket_unit = str(raw.get("bucket_unit", "patient")).strip().lower() or "patient"
        if bucket_unit not in ("patient", "pharmacy"):
            raise ValueError(f"bucket_unit must be 'patient' or 'pharmacy', got '{bucket_unit}'")
        return cls(
            experiment_id=str(raw["experiment_id"]),
            window_id=str(raw.get("window_id", "win-default")),
            expected_bps_by_variant={str(k): int(v) for k, v in raw["expected_bps_by_variant"].items()},
            observed_by_variant={
                str(k): {
                    "exposed": int(v.get("exposed", 0)),
                    "orders": int(v.get("orders", 0)),
                    "refunds": int(v.get("refunds", 0)),
                    "clusters": int(v.get("clusters", 0)),
                }
                for k, v in raw["observed_by_variant"].items()
            },
            alpha=float(raw.get("alpha", 0.001)),
            min_sample_size=int(raw.get("min_sample_size", 30)),
            bucket_unit=bucket_unit,
            window_seq=max(1, int(raw.get("window_seq", 1))),
            min_cluster_count=max(1, int(raw.get("min_cluster_count", 8))),
            max_observe_windows=max(1, int(raw.get("max_observe_windows", 3))),
        )


@dataclass(frozen=True, slots=True)
class SrmInspectionReport:
    """Diagnostic output of SRM Chi-square test and per-bucket 0/0 safe refund rates."""

    experiment_id: str
    window_id: str
    total_exposed: int
    total_orders: int
    total_refunds: int
    degrees_of_freedom: int
    chi2_stat: float
    p_value: float
    alpha: float
    is_srm_alert: bool
    srm_status: str
    empty_buckets: tuple[str, ...]
    bucket_details: tuple[BucketObservation, ...]
    bucket_unit: str = "patient"
    total_clusters: int = 0
    window_seq: int = 1
    conclusion: str = "CONCLUSIVE"

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "window_id": self.window_id,
            "total_exposed": self.total_exposed,
            "total_orders": self.total_orders,
            "total_refunds": self.total_refunds,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi2_stat": self.chi2_stat,
            "p_value": self.p_value,
            "alpha": self.alpha,
            "is_srm_alert": self.is_srm_alert,
            "srm_status": self.srm_status,
            "empty_buckets": list(self.empty_buckets),
            "bucket_details": [item.to_dict() for item in self.bucket_details],
            "bucket_unit": self.bucket_unit,
            "total_clusters": self.total_clusters,
            "window_seq": self.window_seq,
            "conclusion": self.conclusion,
        }
