"""Unit tests for M7 rx_ab_audit_trail."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pharmacy_ab_arbiter.core import RxWalDatabase
from pharmacy_ab_arbiter.ortho_layer_router import LayerAssignmentDecision, OrthogonalRoutingVerdict
from pharmacy_ab_arbiter.refund_spike_breaker import BreakerDecision
from pharmacy_ab_arbiter.rx_ab_audit_trail import AuditTrailError, RxAbAuditTrailService
from pharmacy_ab_arbiter.rx_exp_state_store import RxExpStateService


class TestRxAbAuditTrail(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = RxWalDatabase(Path(self.tmp_dir.name) / "audit_test.db")
        self.state_svc = RxExpStateService(self.db)
        self.audit = RxAbAuditTrailService(self.db, state_service=self.state_svc)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_epoch_broadcast_writes_config_sync_audit_entry(self) -> None:
        broadcast = self.state_svc.deploy_experiment(
            {
                "experiment_id": "exp_cold_chain_badge",
                "layer_id": "L_COLD_CHAIN_BADGE",
                "layer_salt": "salt_cold_chain_e7b",
                "baseline_variant": "control_standard_eta",
                "variants": [
                    {"variant_id": "control_standard_eta", "weight": 0.6},
                    {"variant_id": "treat_insulated_pack_tag", "weight": 0.4},
                ],
                "guardrail": {"trip_refund_delta": 0.032},
            },
            expected_version=0,
        )
        self.assertEqual(self.audit.active_global_config_hash, broadcast.global_config_hash)
        syncs = self.audit.list_recent(record_kind="CONFIG_EPOCH_SYNC")
        self.assertEqual(len(syncs), 1)
        self.assertEqual(syncs[0]["config_hash"], broadcast.config_hash)

    def test_record_routing_verdict_persists_to_wal(self) -> None:
        verdict = OrthogonalRoutingVerdict(
            request_id="req-aud-01",
            patient_token="pat_aud_01",
            global_config_hash="hash_global_v1",
            layer_decisions=(
                LayerAssignmentDecision(
                    experiment_id="exp_rx_recall_v3",
                    layer_id="L_RX_RECALL",
                    state_version=1,
                    experiment_state="ACTIVE",
                    config_hash="hash_layer_v1",
                    hashed_slot=2210,
                    hashed_variant="control_bm25_geo",
                    final_variant="control_bm25_geo",
                    winning_rule_id=None,
                    overridden_rule_ids=(),
                    override_reason=None,
                ),
            ),
            conflict_trace=(),
        )
        entry = self.audit.record_routing_verdict(verdict)
        self.assertEqual(entry.record_kind, "ASSIGNMENT_VERDICT")
        fetched = self.audit.list_recent(record_kind="ASSIGNMENT_VERDICT")
        self.assertEqual(len(fetched), 1)
        self.assertEqual(fetched[0]["payload"]["request_id"], "req-aud-01")

    def test_record_breaker_trip_emits_rollback_voucher_and_srm_alert(self) -> None:
        decision = BreakerDecision(
            experiment_id="exp_rx_recall_v3",
            window_id="win-trip-01",
            previous_state="PROBATION",
            next_state="OPEN_TRIPPED",
            triggered_rollback=True,
            offending_variant="treat_symptom_emb_v2",
            peak_refund_rate=0.104,
            baseline_refund_rate=0.022,
            refund_delta=0.082,
            welford_z_score=5.12,
            severity_logits=(-3.2, 2.1, 6.4),
            severity_probabilities=(0.0001, 0.0134, 0.9865),
            srm_status="SRM_ALERT",
            is_srm_alert=True,
            pre_config_hash="hash_pre",
            post_config_hash="hash_post",
            post_state_version=2,
            decision_reason="refund_spike_exceeded_guardrail_trip_to_baseline",
        )
        entry, voucher = self.audit.record_breaker_evaluation(decision, layer_id="L_RX_RECALL")
        self.assertIsNotNone(voucher)
        assert voucher is not None
        self.assertEqual(entry.record_kind, "BREAKER_ROLLBACK_VOUCHER")
        self.assertEqual(voucher.post_config_hash, "hash_post")
        counts = self.audit.summary_counts()
        self.assertEqual(counts.get("SRM_ALERT"), 1)
        self.assertEqual(counts.get("BREAKER_ROLLBACK_VOUCHER"), 1)

    def test_record_healthy_breaker_logs_guardrail_check_without_voucher(self) -> None:
        decision = BreakerDecision(
            experiment_id="exp_rx_recall_v3",
            window_id="win-ok-01",
            previous_state="CLOSED",
            next_state="CLOSED",
            triggered_rollback=False,
            offending_variant="treat_symptom_emb_v2",
            peak_refund_rate=0.023,
            baseline_refund_rate=0.022,
            refund_delta=0.001,
            welford_z_score=0.25,
            severity_logits=(2.2, 0.4, -1.0),
            severity_probabilities=(0.82, 0.14, 0.04),
            srm_status="HEALTHY",
            is_srm_alert=False,
            pre_config_hash="hash_pre",
            post_config_hash="hash_pre",
            post_state_version=1,
            decision_reason="refund_rate_within_guardrail",
        )
        entry, voucher = self.audit.record_breaker_evaluation(decision, layer_id="L_RX_RECALL")
        self.assertIsNone(voucher)
        self.assertEqual(entry.record_kind, "GUARDRAIL_CHECK")

    def test_atomic_json_snapshot_export_leaves_no_temp_files(self) -> None:
        self.test_record_breaker_trip_emits_rollback_voucher_and_srm_alert()
        export_dir = Path(self.tmp_dir.name) / "exports"
        export_path = export_dir / "audit_snapshot.json"
        written = self.audit.export_audit_snapshot(export_path)
        self.assertTrue(written.is_file())
        data = json.loads(written.read_text(encoding="utf-8"))
        self.assertIn("entries", data)
        self.assertIn("counts_by_kind", data)
        leftover_temps = [p for p in export_dir.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftover_temps, [])

    def test_blank_record_kind_rejected(self) -> None:
        with self.assertRaises(AuditTrailError):
            self.audit.ledger.append_record(
                record_kind="   ",
                experiment_id="exp_1",
                layer_id="L_1",
                config_hash="h1",
                state_version=1,
                payload={},
            )


if __name__ == "__main__":
    unittest.main()
