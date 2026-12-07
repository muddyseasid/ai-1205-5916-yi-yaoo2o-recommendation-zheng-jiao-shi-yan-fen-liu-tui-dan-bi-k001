"""Unit tests for M1 rx_traffic_hasher (including  batch=1 vs batch=N parity)."""

from __future__ import annotations

import random
import unittest

from pharmacy_ab_arbiter.rx_traffic_hasher import (
    LayerBucketSpec,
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

    def _pharmacy_layer(self) -> LayerBucketSpec:
        return self.svc.build_layer_spec(
            experiment_id="exp_otc_rerank_night",
            layer_id="L_OTC_RERANK",
            layer_salt="salt_otc_rerank_2026_q4_c31",
            slices=[
                {"variant_id": "control_margin_dist", "start_bps": 0, "end_bps": 5000},
                {"variant_id": "treat_night_courier_boost", "start_bps": 5000, "end_bps": 10000},
            ],
            bucket_unit="pharmacy",
        )

    def test_pharmacy_bucket_unit_same_store_same_group(self) -> None:
        """Pharmacy-unit layer: different patients at the same store land in one group."""
        layer = self._pharmacy_layer()
        reqs = [
            {"request_id": f"req-store-{i}", "patient_token": f"pat_night_{i:03d}", "pharmacy_id": "phm_sh_pudong_014"}
            for i in range(6)
        ]
        results = [self.svc.assign_single(r, layer) for r in reqs]
        slots = {r.bucket_slot for r in results}
        variants = {r.variant_id for r in results}
        self.assertEqual(len(slots), 1, "same pharmacy must collapse to a single bucket slot")
        self.assertEqual(len(variants), 1, "same pharmacy natural traffic must fall into one group")
        for r in results:
            self.assertEqual(r.bucket_unit, "pharmacy")
            self.assertEqual(r.hash_key, "phm_sh_pudong_014")

    def test_pharmacy_bucket_unit_distribution_across_stores(self) -> None:
        """Pharmacy-unit layer: distinct stores split across both variants, keyed by store not patient."""
        layer = self._pharmacy_layer()
        variants_seen: dict[str, set[str]] = {"control_margin_dist": set(), "treat_night_courier_boost": set()}
        for idx in range(60):
            pharmacy_id = f"phm_store_{idx:03d}"
            # Two different patients at the same store must agree.
            r1 = self.svc.assign_single(
                {"request_id": f"req-a-{idx}", "patient_token": f"pat_alpha_{idx}", "pharmacy_id": pharmacy_id},
                layer,
            )
            r2 = self.svc.assign_single(
                {"request_id": f"req-b-{idx}", "patient_token": f"pat_beta_{idx}", "pharmacy_id": pharmacy_id},
                layer,
            )
            self.assertEqual(r1.variant_id, r2.variant_id)
            variants_seen[r1.variant_id].add(pharmacy_id)
        self.assertGreater(len(variants_seen["control_margin_dist"]), 10)
        self.assertGreater(len(variants_seen["treat_night_courier_boost"]), 10)

    def test_pharmacy_bucket_unit_batch_parity(self) -> None:
        """Pharmacy-unit batch=N must match batch=1 exactly."""
        layer = self._pharmacy_layer()
        requests = [
            {"request_id": f"req-p-{i}", "patient_token": f"pat_p_{i}", "pharmacy_id": f"phm_p_{i % 7}"}
            for i in range(30)
        ]
        parity = self.svc.verify_batch_parity(requests, layer)
        self.assertTrue(parity["parity_ok"])
        self.assertEqual(parity["mismatched_request_ids"], [])

    def test_invalid_bucket_unit_rejected(self) -> None:
        with self.assertRaises(TrafficHashError):
            self.svc.build_layer_spec(
                experiment_id="exp_bad_unit",
                layer_id="L_BAD_UNIT",
                layer_salt="salt_bad_unit",
                slices=[{"variant_id": "control", "start_bps": 0, "end_bps": 10000}],
                bucket_unit="district",
            )


if __name__ == "__main__":
    unittest.main()
