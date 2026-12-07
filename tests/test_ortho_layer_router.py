"""Unit tests for M2 ortho_layer_router ( rule permutation invariance &  config_hash sync)."""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from pharmacy_ab_arbiter.core import RxWalDatabase
from pharmacy_ab_arbiter.ortho_layer_router import (
    OrthoLayerRouterService,
    PharmacyTrafficContext,
    RouterConfigError,
    RoutingPolicyRule,
)
from pharmacy_ab_arbiter.rx_exp_state_store import RxExpStateService


SAMPLE_RULES = [
    {
        "rule_id": "POL-NIGHT-ALLOW",
        "priority_rank": 40,
        "specificity_score": 60,
        "layer_id": "L_OTC_RERANK",
        "match_conditions": {"is_night_order": True, "is_prescription": False},
        "action": "ALLOW_EXPERIMENT",
        "target_variant": None,
        "exclusion_group": "OTC_NIGHT_MODE",
        "reason": "night_eligible",
    },
    {
        "rule_id": "POL-INSURANCE-SUPPRESS",
        "priority_rank": 15,
        "specificity_score": 95,
        "layer_id": "L_OTC_RERANK",
        "match_conditions": {"medical_insurance_pay": True, "is_night_order": True},
        "action": "SUPPRESS_LAYER",
        "target_variant": "control_margin_dist",
        "exclusion_group": "OTC_NIGHT_MODE",
        "reason": "insurance_pinned_control",
    },
    {
        "rule_id": "POL-RX-STRICT-HOLD",
        "priority_rank": 10,
        "specificity_score": 90,
        "layer_id": "L_RX_RECALL",
        "match_conditions": {"is_prescription": True, "city_tier": "strict_rx_pilot"},
        "action": "FORCE_VARIANT",
        "target_variant": "control_bm25_geo",
        "exclusion_group": "RX_COMPLIANCE",
        "reason": "strict_rx_holdout",
    },
]


class TestOrthoLayerRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = RxWalDatabase(Path(self.tmp_dir.name) / "router_test.db")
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
                "guardrail": {"trip_refund_delta": 0.035},
            },
            expected_version=0,
        )
        self.state_svc.deploy_experiment(
            {
                "experiment_id": "exp_otc_rerank_night",
                "layer_id": "L_OTC_RERANK",
                "layer_salt": "salt_otc_rerank_2026_q4_c31",
                "baseline_variant": "control_margin_dist",
                "variants": [
                    {"variant_id": "control_margin_dist", "weight": 0.5},
                    {"variant_id": "treat_night_courier_boost", "weight": 0.5},
                ],
                "guardrail": {"trip_refund_delta": 0.030},
            },
            expected_version=0,
        )
        self.router = OrthoLayerRouterService(rules=SAMPLE_RULES, state_service=self.state_svc)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_rule_permutation_invariance(self) -> None:
        """Permuting conflicting rule order must yield identical routing verdicts."""
        ctx = PharmacyTrafficContext(
            request_id="req-perm-001",
            patient_token="pat_cd_1920445",
            pharmacy_id="phm_cd_01",
            drug_category="chronic_diabetes_otc",
            is_prescription=False,
            requires_cold_chain=False,
            pharmacy_has_thermal_pack=True,
            is_night_order=True,
            medical_insurance_pay=True,
            city_tier="tier2",
        )
        baseline_verdict = self.router.route_request(ctx)
        otc_decision = next(d for d in baseline_verdict.layer_decisions if d.layer_id == "L_OTC_RERANK")
        self.assertEqual(otc_decision.winning_rule_id, "POL-INSURANCE-SUPPRESS")
        self.assertIn("POL-NIGHT-ALLOW", otc_decision.overridden_rule_ids)
        self.assertEqual(otc_decision.final_variant, "control_margin_dist")

        rng = random.Random(2026)
        for _ in range(5):
            shuffled = list(SAMPLE_RULES)
            rng.shuffle(shuffled)
            self.router.set_rules(shuffled)
            permuted_verdict = self.router.route_request(ctx)
            self.assertEqual(baseline_verdict.to_dict(), permuted_verdict.to_dict())

    def test_tie_break_specificity_and_rule_id_order(self) -> None:
        tie_rules = [
            RoutingPolicyRule("POL-Z", 10, 50, "L_RX_RECALL", {"is_prescription": True}, "FORCE_VARIANT", "treat_symptom_emb_v2", "G1", "z"),
            RoutingPolicyRule("POL-A", 10, 90, "L_RX_RECALL", {"is_prescription": True}, "FORCE_VARIANT", "control_bm25_geo", "G1", "a"),
        ]
        self.router.set_rules(list(tie_rules))
        ctx = PharmacyTrafficContext.from_dict(
            {"request_id": "req-tie", "patient_token": "pat_tie_99", "is_prescription": True}
        )
        v1 = self.router.route_request(ctx)
        self.router.set_rules(list(reversed(tie_rules)))
        v2 = self.router.route_request(ctx)
        self.assertEqual(v1.to_dict(), v2.to_dict())
        rx_dec = next(d for d in v1.layer_decisions if d.layer_id == "L_RX_RECALL")
        self.assertEqual(rx_dec.winning_rule_id, "POL-A")

    def test_config_hash_updates_on_deploy_and_trip(self) -> None:
        """Router active_global_config_hash must automatically match M6 state epochs."""
        initial_hash = self.state_svc.get_global_config_hash()
        self.assertEqual(self.router.active_global_config_hash, initial_hash)

        broadcast = self.state_svc.trip_to_baseline("exp_rx_recall_v3", expected_version=1)
        self.assertEqual(self.router.active_global_config_hash, broadcast.global_config_hash)
        self.assertNotEqual(self.router.active_global_config_hash, initial_hash)

        verdict = self.router.route_request({"request_id": "req-post", "patient_token": "pat_post_01"})
        self.assertEqual(verdict.global_config_hash, broadcast.global_config_hash)
        rx_dec = next(d for d in verdict.layer_decisions if d.layer_id == "L_RX_RECALL")
        self.assertEqual(rx_dec.final_variant, "control_bm25_geo")

    def test_stale_expected_config_hash_rejected(self) -> None:
        with self.assertRaises(RouterConfigError):
            self.router.route_request(
                {"request_id": "req-stale", "patient_token": "pat_stale_01"},
                expected_global_config_hash="0000deadbeef",
            )

    def test_duplicate_rule_id_rejected(self) -> None:
        dup = [SAMPLE_RULES[0], dict(SAMPLE_RULES[0])]
        with self.assertRaises(RouterConfigError):
            self.router.set_rules(dup)

    def test_batch_routing_preserves_multi_layer_orthogonality(self) -> None:
        batch = [
            {"request_id": f"req-b-{i}", "patient_token": f"pat_multi_{i}"}
            for i in range(10)
        ]
        verdicts = self.router.route_batch(batch)
        self.assertEqual(len(verdicts), 10)
        for v in verdicts:
            self.assertEqual(len(v.layer_decisions), 2)


class TestOrthoLayerRouterPharmacyBucket(unittest.TestCase):
    """Router-level integration for pharmacy-unit bucketing and fingerprint invalidation."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = RxWalDatabase(Path(self.tmp_dir.name) / "router_pharmacy_test.db")
        self.state_svc = RxExpStateService(self.db)
        self.state_svc.deploy_experiment(
            {
                "experiment_id": "exp_otc_rerank_night",
                "layer_id": "L_OTC_RERANK",
                "layer_salt": "salt_otc_rerank_2026_q4_c31",
                "baseline_variant": "control_margin_dist",
                "bucket_unit": "pharmacy",
                "variants": [
                    {"variant_id": "control_margin_dist", "weight": 0.5},
                    {"variant_id": "treat_night_courier_boost", "weight": 0.5},
                ],
                "guardrail": {"trip_refund_delta": 0.030},
            },
            expected_version=0,
        )
        self.router = OrthoLayerRouterService(rules=[], state_service=self.state_svc)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_same_store_natural_traffic_lands_in_one_group(self) -> None:
        """Night rerank layer bucketed by pharmacy: same store patients share one variant."""
        variants = set()
        slots = set()
        for idx in range(8):
            verdict = self.router.route_request(
                {
                    "request_id": f"req-night-{idx}",
                    "patient_token": f"pat_night_{idx:03d}",
                    "pharmacy_id": "phm_sh_pudong_014",
                    "is_night_order": True,
                }
            )
            dec = next(d for d in verdict.layer_decisions if d.layer_id == "L_OTC_RERANK")
            variants.add(dec.final_variant)
            slots.add(dec.hashed_slot)
            self.assertEqual(dec.bucket_unit, "pharmacy")
        self.assertEqual(len(variants), 1)
        self.assertEqual(len(slots), 1)

    def test_bucket_unit_update_invalidates_old_fingerprint(self) -> None:
        """Redeploying with a different bucket_unit mints a new config_hash; stale hash rejected."""
        old_hash = self.router.active_global_config_hash
        old_layer_hash = self.router.active_layer_hashes()["L_OTC_RERANK"]

        self.state_svc.deploy_experiment(
            {
                "experiment_id": "exp_otc_rerank_night",
                "layer_id": "L_OTC_RERANK",
                "layer_salt": "salt_otc_rerank_2026_q4_c31",
                "baseline_variant": "control_margin_dist",
                "bucket_unit": "patient",
                "variants": [
                    {"variant_id": "control_margin_dist", "weight": 0.5},
                    {"variant_id": "treat_night_courier_boost", "weight": 0.5},
                ],
                "guardrail": {"trip_refund_delta": 0.030},
            },
            expected_version=1,
        )
        self.assertNotEqual(self.router.active_global_config_hash, old_hash)
        self.assertNotEqual(self.router.active_layer_hashes()["L_OTC_RERANK"], old_layer_hash)

        verdict = self.router.route_request(
            {"request_id": "req-after-switch", "patient_token": "pat_switch_01", "pharmacy_id": "phm_sh_pudong_014"}
        )
        dec = next(d for d in verdict.layer_decisions if d.layer_id == "L_OTC_RERANK")
        self.assertEqual(dec.bucket_unit, "patient")

        with self.assertRaises(RouterConfigError):
            self.router.route_request(
                {"request_id": "req-stale-fp", "patient_token": "pat_stale_fp"},
                expected_global_config_hash=old_hash,
            )


if __name__ == "__main__":
    unittest.main()
