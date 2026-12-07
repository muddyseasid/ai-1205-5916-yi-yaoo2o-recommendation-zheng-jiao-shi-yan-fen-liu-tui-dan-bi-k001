"""End-to-end integration tests: full workflow,  multi-module hash propagation, CLI, and live HTTP server."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from pharmacy_ab_arbiter.cli import build_arbiter_runtime, run_degraded_workflow, run_demo_workflow
from pharmacy_ab_arbiter.server import create_http_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestEndToEndArbiter(unittest.TestCase):
    def test_full_workflow_and_three_module_hash_propagation(self) -> None:
        """M6 deploy/trip/rollback propagates config_hash across M2 router, M4 breaker, and M7 audit."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            runtime = build_arbiter_runtime(db_path=Path(tmp_dir) / "e2e.db", seed_if_empty=True)
            h_init = runtime.state_service.get_global_config_hash()
            self.assertEqual(runtime.router_service.active_global_config_hash, h_init)
            self.assertEqual(runtime.breaker_service.active_global_config_hash, h_init)
            self.assertEqual(runtime.audit_service.active_global_config_hash, h_init)

            broadcast = runtime.state_service.trip_to_baseline("exp_rx_recall_v3", expected_version=1)
            h_post = broadcast.global_config_hash
            self.assertNotEqual(h_init, h_post)
            self.assertEqual(runtime.router_service.active_global_config_hash, h_post)
            self.assertEqual(runtime.breaker_service.active_global_config_hash, h_post)
            self.assertEqual(runtime.audit_service.active_global_config_hash, h_post)

            verdict = runtime.router_service.route_request(
                {"request_id": "req-e2e-1", "patient_token": "pat_sh_8841209"}
            )
            self.assertEqual(verdict.global_config_hash, h_post)
            rx_dec = next(d for d in verdict.layer_decisions if d.layer_id == "L_RX_RECALL")
            self.assertEqual(rx_dec.final_variant, "control_bm25_geo")

    def test_demo_workflow_produces_rollback_voucher_and_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            export_path = Path(tmp_dir) / "snapshot.json"
            result = run_demo_workflow(
                db_path=Path(tmp_dir) / "demo.db",
                export_path=export_path,
            )
            self.assertEqual(result["mode"], "demo")
            self.assertTrue(result["hash_propagated_across_modules"])
            self.assertTrue(result["snapshot_exported"])
            self.assertGreaterEqual(len(result["rollback_vouchers"]), 1)
            self.assertNotEqual(
                result["initial_global_config_hash"],
                result["post_trip_global_config_hash"],
            )

    def test_degraded_workflow_handles_all_dirty_traps(self) -> None:
        result = run_degraded_workflow()
        self.assertEqual(result["mode"], "degraded")
        self.assertEqual(result["empty_bucket_srm_status"], "NO_TRAFFIC")
        self.assertEqual(result["budget_total_bps"], 10_000)
        self.assertTrue(result["batch_parity_ok"])
        self.assertTrue(result["rule_permutation_invariant"])
        self.assertTrue(result["optimistic_lock_conflict_caught"])

    def test_cli_demo_and_degraded_subprocesses(self) -> None:
        env = {"PYTHONPATH": str(PROJECT_ROOT / "src")}
        for subcmd in ("demo", "degraded"):
            proc = subprocess.run(
                [sys.executable, "-m", "pharmacy_ab_arbiter.cli", subcmd],
                cwd=str(PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["mode"], subcmd)

    def test_live_http_server_assign_evaluate_deploy_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            server = create_http_server(
                host="127.0.0.1",
                port=0,
                db_path=Path(tmp_dir) / "http_e2e.db",
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"

                with urllib.request.urlopen(f"{base_url}/healthz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")
                    self.assertEqual(health["wal"]["journal_mode"], "WAL")

                with urllib.request.urlopen(f"{base_url}/routes", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    routes_doc = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(routes_doc["experiments"]), 3)

                assign_req = urllib.request.Request(
                    f"{base_url}/api/v1/rxab/assign",
                    data=json.dumps(
                        {
                            "request_id": "req-http-01",
                            "patient_token": "pat_sh_8841209",
                            "pharmacy_id": "phm_sh_01",
                            "is_prescription": False,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(assign_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    assigned = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(assigned["verdicts"][0]["layer_decisions"]), 3)

                eval_req = urllib.request.Request(
                    f"{base_url}/api/v1/rxab/guardrail/evaluate",
                    data=json.dumps(
                        {
                            "experiment_id": "exp_rx_recall_v3",
                            "window_id": "win-http-spike",
                            "bucket_observations": {
                                "control_bm25_geo": {"exposed": 4000, "orders": 1000, "refunds": 22},
                                "treat_symptom_emb_v2": {"exposed": 3000, "orders": 900, "refunds": 110},
                                "treat_chronic_repeat_v3": {"exposed": 3000, "orders": 900, "refunds": 21},
                            },
                            "historical_refund_rates": [0.021, 0.022, 0.020, 0.023],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(eval_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    evaluated = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(evaluated["decision"]["triggered_rollback"])
                    self.assertIsNotNone(evaluated["rollback_voucher"])

                with urllib.request.urlopen(f"{base_url}/api/v1/rxab/audit/recent?limit=10", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    audit_doc = json.loads(resp.read().decode("utf-8"))
                    self.assertGreaterEqual(len(audit_doc["records"]), 2)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_live_http_server_optimistic_lock_conflict_returns_409(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            server = create_http_server(
                host="127.0.0.1",
                port=0,
                db_path=Path(tmp_dir) / "http_conflict.db",
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                deploy_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/rxab/experiment/deploy",
                    data=json.dumps(
                        {
                            "experiment_id": "exp_rx_recall_v3",
                            "layer_id": "L_RX_RECALL",
                            "layer_salt": "salt_rx_recall_2026_q4_a9f",
                            "baseline_variant": "control_bm25_geo",
                            "variants": [
                                {"variant_id": "control_bm25_geo", "weight": 0.5},
                                {"variant_id": "treat_symptom_emb_v2", "weight": 0.5},
                            ],
                            "expected_version": 99,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(deploy_req, timeout=3)
                self.assertEqual(ctx.exception.code, 409)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_seeded_night_layer_pharmacy_unit_same_store_one_group(self) -> None:
        """Seeded night-rerank layer buckets by pharmacy: one store's patients share a variant."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            runtime = build_arbiter_runtime(db_path=Path(tmp_dir) / "e2e_pharmacy.db", seed_if_empty=True)
            snap = runtime.state_service.get_experiment("exp_otc_rerank_night")
            assert snap is not None
            self.assertEqual(snap.bucket_unit, "pharmacy")

            variants = set()
            for idx in range(6):
                verdict = runtime.router_service.route_request(
                    {
                        "request_id": f"req-e2e-night-{idx}",
                        "patient_token": f"pat_e2e_{idx:03d}",
                        "pharmacy_id": "phm_sh_pudong_014",
                        "is_night_order": True,
                    }
                )
                dec = next(d for d in verdict.layer_decisions if d.layer_id == "L_OTC_RERANK")
                variants.add(dec.final_variant)
                self.assertEqual(dec.bucket_unit, "pharmacy")
            self.assertEqual(len(variants), 1)

    def test_breaker_pharmacy_unit_big_store_doubling_no_srm_alert(self) -> None:
        """Breaker SRM follows bucket unit: one big store doubling orders stays HEALTHY."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            runtime = build_arbiter_runtime(db_path=Path(tmp_dir) / "e2e_breaker_unit.db", seed_if_empty=True)
            decision = runtime.breaker_service.evaluate_window(
                {
                    "experiment_id": "exp_otc_rerank_night",
                    "window_id": "win-e2e-store-double",
                    "bucket_observations": {
                        "control_margin_dist": {"exposed": 5000, "orders": 1200, "refunds": 22, "clusters": 25},
                        "treat_stockout_aware": {"exposed": 2500, "orders": 600, "refunds": 11, "clusters": 12},
                        "treat_night_courier_boost": {"exposed": 5000, "orders": 1800, "refunds": 33, "clusters": 13},
                    },
                    "historical_refund_rates": [0.018, 0.018, 0.019, 0.018],
                }
            )
            self.assertEqual(decision.bucket_unit, "pharmacy")
            self.assertFalse(decision.is_srm_alert)
            self.assertEqual(decision.srm_status, "HEALTHY")
            self.assertEqual(decision.srm_conclusion, "CONCLUSIVE")

    def test_live_http_server_deploy_salt_conflict_returns_409(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            server = create_http_server(
                host="127.0.0.1",
                port=0,
                db_path=Path(tmp_dir) / "http_salt_conflict.db",
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                deploy_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/rxab/experiment/deploy",
                    data=json.dumps(
                        {
                            "experiment_id": "exp_http_salt_clone",
                            "layer_id": "L_HTTP_FREE",
                            "layer_salt": "salt_rx_recall_2026_q4_a9f",
                            "baseline_variant": "control_x",
                            "variants": [{"variant_id": "control_x", "weight": 1.0}],
                            "expected_version": 0,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(deploy_req, timeout=3)
                self.assertEqual(ctx.exception.code, 409)
                body = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertEqual(body["conflict_kind"], "SALT_COLLISION")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
