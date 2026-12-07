"""Unit tests for M4 refund_spike_breaker ( max-shifted Softmax &  config_hash sync)."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from pharmacy_ab_arbiter.core import RxWalDatabase
from pharmacy_ab_arbiter.refund_spike_breaker import BreakerStateError, RefundSpikeBreakerService
from pharmacy_ab_arbiter.rx_exp_state_store import RxExpStateService


class TestRefundSpikeBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = RxWalDatabase(Path(self.tmp_dir.name) / "breaker_test.db")
        self.state_svc = RxExpStateService(self.db)
        self.state_svc.deploy_experiment(
            {
                "experiment_id": "exp_rx_recall_v3",
                "layer_id": "L_RX_RECALL",
                "layer_salt": "salt_rx_recall_2026_q4_a9f",
                "baseline_variant": "control_bm25_geo",
                "variants": [
                    {"variant_id": "control_bm25_geo", "weight": 0.4},
                    {"variant_id": "treat_symptom_emb_v2", "weight": 0.6},
                ],
                "guardrail": {
                    "baseline_refund_rate": 0.022,
                    "warning_refund_delta": 0.015,
                    "trip_refund_delta": 0.035,
                    "warning_z_score": 2.33,
                    "trip_z_score": 3.09,
                    "consecutive_spike_windows": 2,
                    "trip_probability_threshold": 0.65,
                    "cooldown_windows": 2,
                },
            },
            expected_version=0,
        )
        self.breaker = RefundSpikeBreakerService(db=self.db, state_service=self.state_svc)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_extreme_logits_max_shifted_softmax_stability(self) -> None:
        """Local extremum max-shifted Softmax avoids overflow/underflow and is shift-invariant."""
        pos_probs = self.breaker.calibrate_decision_probabilities([1000.0, 999.5, -1000.0])
        neg_probs = self.breaker.calibrate_decision_probabilities([-1000.0, -1001.0, -1002.0])
        base_probs = self.breaker.calibrate_decision_probabilities([2.0, 1.0, 0.0])
        shifted_probs = self.breaker.calibrate_decision_probabilities([1002.0, 1001.0, 1000.0])

        for vec in (pos_probs, neg_probs, base_probs, shifted_probs):
            self.assertEqual(len(vec), 3)
            self.assertTrue(all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in vec))
            self.assertAlmostEqual(sum(vec), 1.0, places=10)

        for p1, p2 in zip(base_probs, shifted_probs):
            self.assertAlmostEqual(p1, p2, places=12)

    def test_invalid_softmax_inputs_raise_breaker_error(self) -> None:
        with self.assertRaises(BreakerStateError):
            self.breaker.calibrate_decision_probabilities([])
        with self.assertRaises(BreakerStateError):
            self.breaker.calibrate_decision_probabilities([1.0, float("nan"), 0.0])

    def test_healthy_window_stays_closed(self) -> None:
        decision = self.breaker.evaluate_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": "win-ok",
                "bucket_observations": {
                    "control_bm25_geo": {"exposed": 4000, "orders": 1000, "refunds": 22},
                    "treat_symptom_emb_v2": {"exposed": 6000, "orders": 1500, "refunds": 34},
                },
                "historical_refund_rates": [0.021, 0.022, 0.023, 0.022],
            }
        )
        self.assertEqual(decision.next_state, "CLOSED")
        self.assertFalse(decision.triggered_rollback)

    def test_consecutive_refund_spike_trips_to_baseline(self) -> None:
        w1 = self.breaker.evaluate_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": "win-spike-1",
                "bucket_observations": {
                    "control_bm25_geo": {"exposed": 4000, "orders": 1000, "refunds": 22},
                    "treat_symptom_emb_v2": {"exposed": 6000, "orders": 1500, "refunds": 63},
                },
                "historical_refund_rates": [0.021, 0.022, 0.023, 0.022],
            }
        )
        self.assertEqual(w1.next_state, "PROBATION")
        self.assertFalse(w1.triggered_rollback)

        w2 = self.breaker.evaluate_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": "win-spike-2",
                "bucket_observations": {
                    "control_bm25_geo": {"exposed": 4000, "orders": 1000, "refunds": 22},
                    "treat_symptom_emb_v2": {"exposed": 6000, "orders": 1500, "refunds": 120},
                },
                "historical_refund_rates": [0.021, 0.022, 0.023, 0.022],
            }
        )
        self.assertEqual(w2.next_state, "OPEN_TRIPPED")
        self.assertTrue(w2.triggered_rollback)
        self.assertNotEqual(w2.pre_config_hash, w2.post_config_hash)
        snap = self.state_svc.get_experiment("exp_rx_recall_v3")
        assert snap is not None
        self.assertEqual(snap.state, "TRIPPED")
        slices = {s["variant_id"]: s["allocated_bps"] for s in snap.allocations["slices"]}
        self.assertEqual(slices["control_bm25_geo"], 10000)

    def test_breaker_refreshes_config_hash_and_resets_on_redeploy(self) -> None:
        """Redeploying in M6 pushes updated config_hash and resets breaker to CLOSED."""
        self.test_consecutive_refund_spike_trips_to_baseline()
        self.assertEqual(self.breaker.get_status("exp_rx_recall_v3").breaker_state, "OPEN_TRIPPED")

        broadcast = self.state_svc.deploy_experiment(
            {
                "experiment_id": "exp_rx_recall_v3",
                "layer_id": "L_RX_RECALL",
                "layer_salt": "salt_rx_recall_2026_q4_a9f",
                "baseline_variant": "control_bm25_geo",
                "variants": [
                    {"variant_id": "control_bm25_geo", "weight": 0.5},
                    {"variant_id": "treat_symptom_emb_v2", "weight": 0.5},
                ],
                "guardrail": {"trip_refund_delta": 0.040, "consecutive_spike_windows": 2},
            },
            expected_version=2,
        )
        status = self.breaker.get_status("exp_rx_recall_v3")
        self.assertEqual(status.breaker_state, "CLOSED")
        self.assertEqual(status.active_config_hash, broadcast.config_hash)
        self.assertEqual(self.breaker.active_global_config_hash, broadcast.global_config_hash)

    def test_empty_traffic_window_holds_breaker_state_safely(self) -> None:
        decision = self.breaker.evaluate_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": "win-empty",
                "bucket_observations": {
                    "control_bm25_geo": {"exposed": 0, "orders": 0, "refunds": 0},
                    "treat_symptom_emb_v2": {"exposed": 0, "orders": 0, "refunds": 0},
                },
                "historical_refund_rates": [0.022, 0.022],
            }
        )
        self.assertEqual(decision.next_state, "CLOSED")
        self.assertEqual(decision.srm_status, "NO_TRAFFIC")
        self.assertFalse(decision.triggered_rollback)


if __name__ == "__main__":
    unittest.main()
