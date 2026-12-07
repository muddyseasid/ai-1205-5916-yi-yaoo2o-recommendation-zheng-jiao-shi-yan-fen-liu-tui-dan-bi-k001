"""Service facade for SRM inspection and Welford baseline variance analysis."""

from __future__ import annotations

from typing import Any, Sequence

from .contracts import (
    SrmInspectionReport,
    SrmInspectionRequest,
    WelfordSummary,
)
from .srm_detector import (
    WelfordAccumulator,
    evaluate_srm_chi_square,
    safe_ratio,
)


class SrmChiInspectorService:
    """Coordinates Chi-square SRM verification and numerically stable refund metric tracking."""

    def __init__(self, default_alpha: float = 0.001, min_sample_size: int = 30) -> None:
        self.default_alpha = default_alpha
        self.min_sample_size = min_sample_size

    def inspect_window(
        self,
        request: SrmInspectionRequest | dict[str, Any],
    ) -> SrmInspectionReport:
        """Inspect bucket exposure proportions and compute 0/0-safe per-variant refund rates."""
        if isinstance(request, dict):
            payload = dict(request)
            payload.setdefault("alpha", self.default_alpha)
            payload.setdefault("min_sample_size", self.min_sample_size)
            req_obj = SrmInspectionRequest.from_dict(payload)
        else:
            req_obj = request
        return evaluate_srm_chi_square(req_obj)

    def summarize_baseline_series(
        self,
        historical_values: Sequence[float],
        current_value: float | None = None,
    ) -> WelfordSummary:
        """Compute Welford mean, variance, and z-score without catastrophic cancellation."""
        acc = WelfordAccumulator()
        acc.update_many(historical_values)
        return acc.summarize(observed_value=current_value)

    def compute_safe_refund_rate(self, refunds: int, orders: int) -> dict[str, Any]:
        """Compute a single bucket refund rate with explicit 0/0 empty-bucket protection."""
        rate, empty_flag = safe_ratio(float(max(0, refunds)), float(max(0, orders)))
        return {
            "refunds": max(0, int(refunds)),
            "orders": max(0, int(orders)),
            "refund_rate": round(rate, 6),
            "is_empty_bucket": empty_flag,
        }
