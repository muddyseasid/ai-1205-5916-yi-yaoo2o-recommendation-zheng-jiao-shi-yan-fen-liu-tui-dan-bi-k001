"""Unit tests for M3 srm_chi_inspector ( Welford variance &  empty 0/0 guard)."""

from __future__ import annotations

import math
import unittest

from pharmacy_ab_arbiter.srm_chi_inspector import SrmChiInspectorService


class TestSrmChiInspector(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = SrmChiInspectorService(default_alpha=0.001, min_sample_size=30)

    def test_healthy_traffic_proportions_pass_srm(self) -> None:
        report = self.svc.inspect_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": "win-healthy",
                "expected_bps_by_variant": {"control": 5000, "treat_a": 2500, "treat_b": 2500},
                "observed_by_variant": {
                    "control": {"exposed": 5012, "orders": 1000, "refunds": 21},
                    "treat_a": {"exposed": 2495, "orders": 500, "refunds": 11},
                    "treat_b": {"exposed": 2493, "orders": 500, "refunds": 10},
                },
            }
        )
        self.assertFalse(report.is_srm_alert)
        self.assertEqual(report.srm_status, "HEALTHY")
        self.assertGreater(report.p_value, 0.5)
        self.assertEqual(report.empty_buckets, ())

    def test_skewed_traffic_triggers_srm_alert(self) -> None:
        report = self.svc.inspect_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": "win-skewed",
                "expected_bps_by_variant": {"control": 5000, "treat_a": 5000},
                "observed_by_variant": {
                    "control": {"exposed": 6200, "orders": 1200, "refunds": 24},
                    "treat_a": {"exposed": 3800, "orders": 760, "refunds": 19},
                },
            }
        )
        self.assertTrue(report.is_srm_alert)
        self.assertEqual(report.srm_status, "SRM_ALERT")
        self.assertLess(report.p_value, 0.001)
        self.assertGreater(report.chi2_stat, 100.0)

    def test_all_empty_buckets_zero_over_zero_safe(self) -> None:
        """All-zero 0/0 empty buckets must not raise ZeroDivisionError or produce NaN."""
        report = self.svc.inspect_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": "win-zero",
                "expected_bps_by_variant": {"control": 5000, "treat_a": 5000},
                "observed_by_variant": {
                    "control": {"exposed": 0, "orders": 0, "refunds": 0},
                    "treat_a": {"exposed": 0, "orders": 0, "refunds": 0},
                },
            }
        )
        self.assertEqual(report.srm_status, "NO_TRAFFIC")
        self.assertFalse(report.is_srm_alert)
        self.assertEqual(report.p_value, 1.0)
        self.assertEqual(report.chi2_stat, 0.0)
        self.assertEqual(set(report.empty_buckets), {"control", "treat_a"})
        for detail in report.bucket_details:
            self.assertTrue(detail.is_empty_bucket)
            self.assertEqual(detail.refund_rate, 0.0)
            self.assertTrue(math.isfinite(detail.refund_rate))

    def test_partial_empty_bucket_zero_orders_safe(self) -> None:
        """Partial empty bucket with 0 orders returns safe 0.0 refund_rate."""
        rate_info = self.svc.compute_safe_refund_rate(refunds=0, orders=0)
        self.assertEqual(rate_info["refund_rate"], 0.0)
        self.assertTrue(rate_info["is_empty_bucket"])

        report = self.svc.inspect_window(
            {
                "experiment_id": "exp_otc_rerank_night",
                "window_id": "win-partial-zero",
                "expected_bps_by_variant": {"control": 5000, "treat_a": 5000},
                "observed_by_variant": {
                    "control": {"exposed": 500, "orders": 120, "refunds": 3},
                    "treat_a": {"exposed": 0, "orders": 0, "refunds": 0},
                },
            }
        )
        self.assertEqual(report.empty_buckets, ("treat_a",))
        self.assertTrue(math.isfinite(report.chi2_stat))
        self.assertTrue(math.isfinite(report.p_value))

    def test_welford_large_offset_resistance(self) -> None:
        """Welford variance preserves precision under 1e9 large constant baseline."""
        offset = 1_000_000_000.0
        deltas = [0.01, 0.02, 0.03, 0.04, 0.05]
        series = [offset + d for d in deltas]
        summary = self.svc.summarize_baseline_series(series, current_value=offset + 0.06)
        self.assertAlmostEqual(summary.sample_variance, 0.00025, places=8)
        self.assertAlmostEqual(summary.std_dev, math.sqrt(0.00025), places=7)
        self.assertFalse(summary.zero_variance)
        self.assertAlmostEqual(summary.z_score, (0.06 - 0.03) / math.sqrt(0.00025), places=4)

    def test_welford_zero_variance_div_by_zero_guard(self) -> None:
        """Constant series (zero variance) and empty series must not divide by zero."""
        const_series = [1_000_000_000.022] * 6
        summary = self.svc.summarize_baseline_series(const_series, current_value=1_000_000_000.055)
        self.assertTrue(summary.zero_variance)
        self.assertEqual(summary.std_dev, 0.0)
        self.assertEqual(summary.z_score, 0.0)

        empty_summary = self.svc.summarize_baseline_series([], current_value=0.05)
        self.assertEqual(empty_summary.sample_count, 0)
        self.assertTrue(empty_summary.zero_variance)
        self.assertEqual(empty_summary.z_score, 0.0)


if __name__ == "__main__":
    unittest.main()
