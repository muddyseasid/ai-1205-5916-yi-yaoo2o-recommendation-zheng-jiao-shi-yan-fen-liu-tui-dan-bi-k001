"""Pure-stdlib Chi-square SRM detector, 0/0 safe guards, and Welford variance accumulator."""

from __future__ import annotations

import math
from typing import Sequence

from .contracts import (
    BucketObservation,
    SrmInspectionReport,
    SrmInspectionRequest,
    WelfordSummary,
)


def safe_ratio(numerator: float, denominator: float) -> tuple[float, bool]:
    """Compute numerator / denominator safely, guarding 0/0 and non-finite inputs."""
    if not math.isfinite(numerator) or not math.isfinite(denominator) or denominator <= 0.0:
        return 0.0, True
    return float(numerator / denominator), False


def regularized_gamma_q(a: float, x: float) -> float:
    """Compute upper incomplete gamma Q(a, x) = 1 - P(a, x) in pure Python stdlib."""
    if a <= 0.0:
        return 1.0
    if x <= 0.0:
        return 1.0
    if a == 0.5:
        return float(math.erfc(math.sqrt(x)))

    if x < a + 1.0:
        # Power series expansion for lower incomplete gamma P(a, x)
        ap = a
        term = 1.0 / a
        total = term
        for _ in range(250):
            ap += 1.0
            term *= x / ap
            total += term
            if abs(term) <= abs(total) * 1e-13:
                break
        p_val = total * math.exp(-x + a * math.log(x) - math.lgamma(a))
        return max(0.0, min(1.0, 1.0 - p_val))

    # Lentz continued fraction for upper incomplete gamma Q(a, x)
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for idx in range(1, 250):
        an = -idx * (idx - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-13:
            break
    q_val = math.exp(-x + a * math.log(x) - math.lgamma(a)) * h
    return max(0.0, min(1.0, q_val))


def chi_square_p_value(chi2_stat: float, degrees_of_freedom: int) -> float:
    """Compute right-tail p-value P(Chi2_df >= chi2_stat)."""
    if degrees_of_freedom <= 0 or chi2_stat <= 0.0 or not math.isfinite(chi2_stat):
        return 1.0
    return regularized_gamma_q(degrees_of_freedom / 2.0, chi2_stat / 2.0)


class WelfordAccumulator:
    """Single-pass Welford mean and variance tracker immune to large baseline offsets."""

    def __init__(self) -> None:
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            return
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Sequence[float]) -> None:
        for val in values:
            self.update(val)

    def summarize(self, observed_value: float | None = None) -> WelfordSummary:
        if self.count == 0:
            return WelfordSummary(
                sample_count=0,
                mean=0.0,
                population_variance=0.0,
                sample_variance=0.0,
                std_dev=0.0,
                zero_variance=True,
                z_score=0.0,
            )
        pop_var = max(0.0, self.m2 / self.count)
        sample_var = max(0.0, self.m2 / (self.count - 1)) if self.count > 1 else 0.0
        std_dev = math.sqrt(sample_var)
        is_zero_var = std_dev <= 1e-15
        if observed_value is None or not math.isfinite(observed_value) or is_zero_var:
            z_score = 0.0
        else:
            z_score = (observed_value - self.mean) / std_dev
        return WelfordSummary(
            sample_count=self.count,
            mean=self.mean,
            population_variance=pop_var,
            sample_variance=sample_var,
            std_dev=std_dev,
            zero_variance=is_zero_var,
            z_score=z_score,
        )


def evaluate_srm_chi_square(request: SrmInspectionRequest) -> SrmInspectionReport:
    """Run Chi-square SRM goodness-of-fit test with explicit 0/0 empty-bucket protection.

    The test statistic follows the layer bucketing unit: patient-unit layers compare
    exposed-request counts against expected bps, while pharmacy-unit layers compare
    distinct pharmacy (cluster) counts, so one large store doubling its orders cannot
    single-handedly trigger an alert. When the effective unit count is below the
    minimum, the system keeps observing until `max_observe_windows`, then forces a
    low-power conclusion so ramp-up is not blocked indefinitely.
    """
    variants = sorted(request.expected_bps_by_variant.keys())
    total_expected_bps = sum(max(0, request.expected_bps_by_variant[v]) for v in variants)
    pharmacy_unit = request.bucket_unit == "pharmacy"

    bucket_details: list[BucketObservation] = []
    empty_buckets: list[str] = []
    total_exposed = 0
    total_orders = 0
    total_refunds = 0
    total_clusters = 0

    for variant_id in variants:
        obs = request.observed_by_variant.get(variant_id, {})
        exposed = max(0, int(obs.get("exposed", 0)))
        orders = max(0, int(obs.get("orders", 0)))
        refunds = max(0, int(obs.get("refunds", 0)))
        clusters = max(0, int(obs.get("clusters", 0)))
        expected_bps = max(0, int(request.expected_bps_by_variant[variant_id]))
        refund_rate, empty_order_flag = safe_ratio(float(refunds), float(orders))
        is_empty = exposed == 0 or (orders == 0 and empty_order_flag)
        if exposed == 0:
            empty_buckets.append(variant_id)
        total_exposed += exposed
        total_orders += orders
        total_refunds += refunds
        total_clusters += clusters
        bucket_details.append(
            BucketObservation(
                variant_id=variant_id,
                expected_bps=expected_bps,
                exposed_count=exposed,
                order_count=orders,
                refund_count=refunds,
                refund_rate=round(refund_rate, 6),
                is_empty_bucket=is_empty,
                cluster_count=clusters,
            )
        )

    active_variants = [b for b in bucket_details if b.expected_bps > 0]
    df = max(0, len(active_variants) - 1)

    def build_report(
        status: str,
        conclusion: str,
        chi2_stat: float = 0.0,
        p_value: float = 1.0,
        is_alert: bool = False,
    ) -> SrmInspectionReport:
        return SrmInspectionReport(
            experiment_id=request.experiment_id,
            window_id=request.window_id,
            total_exposed=total_exposed,
            total_orders=total_orders,
            total_refunds=total_refunds,
            degrees_of_freedom=df,
            chi2_stat=round(chi2_stat, 6),
            p_value=round(p_value, 8),
            alpha=request.alpha,
            is_srm_alert=is_alert,
            srm_status=status,
            empty_buckets=tuple(empty_buckets),
            bucket_details=tuple(bucket_details),
            bucket_unit=request.bucket_unit,
            total_clusters=total_clusters,
            window_seq=request.window_seq,
            conclusion=conclusion,
        )

    # Effective sample driving the test: pharmacy clusters or patient exposures.
    effective_n = total_clusters if pharmacy_unit else total_exposed
    min_required = request.min_cluster_count if pharmacy_unit else request.min_sample_size

    if total_exposed == 0 and total_clusters == 0:
        return build_report("NO_TRAFFIC", "KEEP_OBSERVING")
    if total_expected_bps <= 0 or len(active_variants) < 2:
        return build_report("INSUFFICIENT_BUCKETS", "KEEP_OBSERVING")

    if effective_n < min_required:
        if request.window_seq < request.max_observe_windows:
            # Too few units to detect skew; keep observing instead of concluding.
            status = "INSUFFICIENT_CLUSTERS" if pharmacy_unit else "BELOW_MIN_SAMPLE"
            return build_report(status, "KEEP_OBSERVING")
        # Observation budget exhausted: conclude now at reduced power to unblock ramp-up.
        forced_conclusion = "FORCED_CONCLUSION_LOW_POWER"
    else:
        forced_conclusion = None

    # Chi-square over the bucketing unit counts (clusters for pharmacy, exposed for patient).
    observed_units = {
        item.variant_id: (item.cluster_count if pharmacy_unit else item.exposed_count)
        for item in active_variants
    }
    unit_total = sum(observed_units.values())
    if unit_total <= 0:
        status = "INSUFFICIENT_CLUSTERS" if pharmacy_unit else "BELOW_MIN_SAMPLE"
        return build_report(status, "KEEP_OBSERVING")

    chi2_stat = 0.0
    for item in active_variants:
        expected_count = unit_total * (item.expected_bps / total_expected_bps)
        if expected_count <= 0.0:
            continue
        diff = observed_units[item.variant_id] - expected_count
        chi2_stat += (diff * diff) / expected_count

    p_value = chi_square_p_value(chi2_stat, df)
    is_alert = p_value < request.alpha
    status = "SRM_ALERT" if is_alert else "HEALTHY"
    conclusion = forced_conclusion or "CONCLUSIVE"
    return build_report(status, conclusion, chi2_stat=chi2_stat, p_value=p_value, is_alert=is_alert)
