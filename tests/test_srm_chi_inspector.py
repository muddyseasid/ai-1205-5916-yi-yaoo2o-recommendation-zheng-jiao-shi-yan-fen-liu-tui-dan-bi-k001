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

    def test_pharmacy_unit_big_store_order_doubling_no_alert(self) -> None:
        """Pharmacy-unit SRM counts stores, so one big store doubling orders cannot trip the alarm."""
        base_observed = {
            "control_margin_dist": {"exposed": 4000, "orders": 1000, "refunds": 20, "clusters": 20},
            "treat_night_courier_boost": {"exposed": 4100, "orders": 1020, "refunds": 22, "clusters": 21},
        }
        steady = self.svc.inspect_window(
            {
                "experiment_id": "exp_otc_rerank_night",
                "window_id": "win-store-steady",
                "bucket_unit": "pharmacy",
                "expected_bps_by_variant": {"control_margin_dist": 5000, "treat_night_courier_boost": 5000},
                "observed_by_variant": base_observed,
            }
        )
        self.assertEqual(steady.srm_status, "HEALTHY")
        self.assertFalse(steady.is_srm_alert)
        self.assertEqual(steady.total_clusters, 41)
        self.assertEqual(steady.conclusion, "CONCLUSIVE")

        # One dominant store doubles its orders: exposed/orders jump, cluster split unchanged.
        doubled = self.svc.inspect_window(
            {
                "experiment_id": "exp_otc_rerank_night",
                "window_id": "win-store-doubled",
                "bucket_unit": "pharmacy",
                "expected_bps_by_variant": {"control_margin_dist": 5000, "treat_night_courier_boost": 5000},
                "observed_by_variant": {
                    "control_margin_dist": {"exposed": 4000, "orders": 1000, "refunds": 20, "clusters": 20},
                    "treat_night_courier_boost": {"exposed": 8200, "orders": 3060, "refunds": 66, "clusters": 21},
                },
            }
        )
        self.assertFalse(doubled.is_srm_alert)
        self.assertEqual(doubled.srm_status, "HEALTHY")
        self.assertEqual(doubled.chi2_stat, steady.chi2_stat)

    def test_pharmacy_unit_skewed_cluster_split_alerts(self) -> None:
        """Pharmacy-unit SRM alerts when the store-level split itself is skewed."""
        report = self.svc.inspect_window(
            {
                "experiment_id": "exp_otc_rerank_night",
                "window_id": "win-store-skewed",
                "bucket_unit": "pharmacy",
                "expected_bps_by_variant": {"control_margin_dist": 5000, "treat_night_courier_boost": 5000},
                "observed_by_variant": {
                    "control_margin_dist": {"exposed": 9000, "orders": 2200, "refunds": 44, "clusters": 31},
                    "treat_night_courier_boost": {"exposed": 3000, "orders": 700, "refunds": 15, "clusters": 9},
                },
            }
        )
        self.assertTrue(report.is_srm_alert)
        self.assertEqual(report.srm_status, "SRM_ALERT")
        self.assertEqual(report.total_clusters, 40)
        self.assertEqual(report.conclusion, "CONCLUSIVE")

    def test_pharmacy_unit_few_stores_keep_observing_then_forced_conclusion(self) -> None:
        """Few pharmacies: system keeps observing, then concludes low-power at the window budget."""
        payload = {
            "experiment_id": "exp_otc_rerank_night",
            "bucket_unit": "pharmacy",
            "expected_bps_by_variant": {"control_margin_dist": 5000, "treat_night_courier_boost": 5000},
            "observed_by_variant": {
                "control_margin_dist": {"exposed": 900, "orders": 210, "refunds": 5, "clusters": 4},
                "treat_night_courier_boost": {"exposed": 880, "orders": 205, "refunds": 4, "clusters": 2},
            },
            "min_cluster_count": 8,
            "max_observe_windows": 3,
        }
        first = self.svc.inspect_window({**payload, "window_id": "win-few-1", "window_seq": 1})
        self.assertEqual(first.srm_status, "INSUFFICIENT_CLUSTERS")
        self.assertEqual(first.conclusion, "KEEP_OBSERVING")
        self.assertFalse(first.is_srm_alert)
        self.assertEqual(first.p_value, 1.0)

        second = self.svc.inspect_window({**payload, "window_id": "win-few-2", "window_seq": 2})
        self.assertEqual(second.conclusion, "KEEP_OBSERVING")

        # Observation budget exhausted: system concludes despite low power to unblock ramp-up.
        third = self.svc.inspect_window({**payload, "window_id": "win-few-3", "window_seq": 3})
        self.assertEqual(third.conclusion, "FORCED_CONCLUSION_LOW_POWER")
        self.assertIn(third.srm_status, ("HEALTHY", "SRM_ALERT"))
        self.assertGreater(third.chi2_stat, 0.0)

    def test_patient_unit_still_uses_exposed_counts(self) -> None:
        """Patient-unit layers keep testing exposed-request counts (unit follows the layer)."""
        report = self.svc.inspect_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": "win-patient-unit",
                "bucket_unit": "patient",
                "expected_bps_by_variant": {"control": 5000, "treat_a": 5000},
                "observed_by_variant": {
                    "control": {"exposed": 6200, "orders": 1200, "refunds": 24, "clusters": 50},
                    "treat_a": {"exposed": 3800, "orders": 760, "refunds": 19, "clusters": 50},
                },
            }
        )
        self.assertTrue(report.is_srm_alert)
        self.assertEqual(report.bucket_unit, "patient")
        self.assertEqual(report.total_clusters, 100)

    def test_invalid_bucket_unit_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.inspect_window(
                {
                    "experiment_id": "exp_x",
                    "window_id": "win-bad-unit",
                    "bucket_unit": "city",
                    "expected_bps_by_variant": {"control": 10000},
                    "observed_by_variant": {"control": {"exposed": 10, "orders": 1, "refunds": 0}},
                }
            )


if __name__ == "__main__":
    unittest.main()
