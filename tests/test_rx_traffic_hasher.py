"""Unit tests for M1 rx_traffic_hasher (including  batch=1 vs batch=N parity)."""

from __future__ import annotations

import random
import unittest

from pharmacy_ab_arbiter.rx_traffic_hasher import (
    RxTrafficHasherService,
    TrafficHashError,
    TrafficHashRequest,
)


class TestRxTrafficHasher(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = RxTrafficHasherService()
        self.layer = self.svc.build_layer_spec(
            experiment_id="exp_rx_recall_v3",
            layer_id="L_RX_RECALL",
            layer_salt="salt_rx_recall_2026_q4_a9f",
            slices=[
                {"variant_id": "control_bm25_geo", "start_bps": 0, "end_bps": 4000},
                {"variant_id": "treat_symptom_emb_v2", "start_bps": 4000, "end_bps": 7000},
                {"variant_id": "treat_chronic_repeat_v3", "start_bps": 7000, "end_bps": 10000},
            ],
        )

    def test_batch_one_vs_batch_n_strict_parity(self) -> None:
        """batch=1 single assignment must match batch=N regardless of order or duplicates."""
        requests = [
            TrafficHashRequest(f"req-{i:03d}", f"pat_sh_{1000 + i}", "phm_01")
            for i in range(40)
        ]
        batch_out = self.svc.assign_batch(requests, self.layer)
        self.assertEqual(len(batch_out), len(requests))

        for req, b_res in zip(requests, batch_out):
            single_res = self.svc.assign_single(req, self.layer)
            self.assertEqual(single_res.bucket_slot, b_res.bucket_slot)
            self.assertEqual(single_res.variant_id, b_res.variant_id)
            self.assertEqual(single_res.digest_prefix, b_res.digest_prefix)

        shuffled = list(requests)
        random.Random(42).shuffle(shuffled)
        shuffled_with_dups = shuffled + requests[:5]
        parity_report = self.svc.verify_batch_parity(shuffled_with_dups, self.layer)
        self.assertTrue(parity_report["parity_ok"])
        self.assertEqual(parity_report["mismatched_request_ids"], [])

    def test_unicode_and_whitespace_normalization_determinism(self) -> None:
        r1 = self.svc.assign_single(
            {"request_id": "req-a", "patient_token": "pat_hz_5520198", "pharmacy_id": "phm_1"},
            self.layer,
        )
        r2 = self.svc.assign_single(
            {"request_id": "req-b", "patient_token": "  pat_hz_5520198  ", "pharmacy_id": "phm_2"},
            self.layer,
        )
        self.assertEqual(r1.bucket_slot, r2.bucket_slot)
        self.assertEqual(r1.variant_id, r2.variant_id)

    def test_different_salts_yield_orthogonal_joint_distribution(self) -> None:
        layer_b = self.svc.build_layer_spec(
            experiment_id="exp_otc_rerank_night",
            layer_id="L_OTC_RERANK",
            layer_salt="salt_otc_rerank_2026_q4_c31",
            slices=[
                {"variant_id": "control_margin_dist", "start_bps": 0, "end_bps": 5000},
                {"variant_id": "treat_stockout_aware", "start_bps": 5000, "end_bps": 10000},
            ],
        )
        tokens = [f"pat_ortho_{idx:04d}" for idx in range(600)]
        ortho = self.svc.measure_cross_layer_orthogonality(tokens, self.layer, layer_b)
        self.assertEqual(ortho["sample_size"], 600)
        self.assertEqual(ortho["distinct_joint_cells"], 6)

    def test_shared_salt_across_layers_rejected(self) -> None:
        layer_dup_salt = self.svc.build_layer_spec(
            experiment_id="exp_otc",
            layer_id="L_OTC_RERANK",
            layer_salt="salt_rx_recall_2026_q4_a9f",
            slices=[{"variant_id": "control", "start_bps": 0, "end_bps": 10000}],
        )
        with self.assertRaises(TrafficHashError):
            self.svc.measure_cross_layer_orthogonality(["pat_1"], self.layer, layer_dup_salt)

    def test_non_contiguous_slot_ranges_rejected(self) -> None:
        with self.assertRaises(TrafficHashError):
            self.svc.build_layer_spec(
                experiment_id="exp_bad",
                layer_id="L_BAD",
                layer_salt="salt_bad",
                slices=[
                    {"variant_id": "control", "start_bps": 0, "end_bps": 4000},
                    {"variant_id": "treat", "start_bps": 4500, "end_bps": 10000},
                ],
            )

    def test_blank_patient_token_rejected(self) -> None:
        with self.assertRaises(TrafficHashError):
            self.svc.assign_single(
                {"request_id": "req-empty", "patient_token": "   "},
                self.layer,
            )


if __name__ == "__main__":
    unittest.main()
