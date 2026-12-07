"""Unit tests for M6 rx_exp_state_store ( WAL BEGIN IMMEDIATE optimistic lock &  broadcast)."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from pharmacy_ab_arbiter.core import OptimisticLockConflictError, RxWalDatabase
from pharmacy_ab_arbiter.rx_exp_state_store import ConfigEpochBroadcast, ExperimentStateError, RxExpStateService


def _sample_spec(weight_treat: float = 0.6) -> dict:
    return {
        "experiment_id": "exp_rx_recall_v3",
        "layer_id": "L_RX_RECALL",
        "layer_salt": "salt_rx_recall_2026_q4_a9f",
        "baseline_variant": "control_bm25_geo",
        "variants": [
            {"variant_id": "control_bm25_geo", "weight": 1.0 - weight_treat},
            {"variant_id": "treat_symptom_emb_v2", "weight": weight_treat},
        ],
        "guardrail": {"baseline_refund_rate": 0.022, "trip_refund_delta": 0.035},
    }


class TestRxExpStateStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "state_wal_test.db"
        self.db = RxWalDatabase(self.db_path)
        self.svc = RxExpStateService(self.db)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_wal_journal_mode_enabled(self) -> None:
        probe = self.db.health_probe()
        self.assertEqual(probe["journal_mode"], "WAL")

    def test_deploy_trip_and_rollback_version_progression(self) -> None:
        b1 = self.svc.deploy_experiment(_sample_spec(0.6), expected_version=0, operator="alice")
        self.assertEqual(b1.state_version, 1)
        self.assertEqual(b1.state, "ACTIVE")

        b2 = self.svc.trip_to_baseline("exp_rx_recall_v3", expected_version=1, reason="spike_detected")
        self.assertEqual(b2.state_version, 2)
        self.assertEqual(b2.state, "TRIPPED")
        self.assertNotEqual(b1.config_hash, b2.config_hash)

        b3 = self.svc.rollback_to_version("exp_rx_recall_v3", target_version=1, expected_version=2)
        self.assertEqual(b3.state_version, 3)
        self.assertEqual(b3.state, "ROLLED_BACK")
        history = self.svc.get_epoch_history("exp_rx_recall_v3")
        self.assertEqual([h["version_num"] for h in history], [3, 2, 1])

    def test_concurrent_optimistic_lock_only_one_winner(self) -> None:
        """Concurrent threads racing with BEGIN IMMEDIATE on version=1 yield 1 winner and N-1 conflicts."""
        self.svc.deploy_experiment(_sample_spec(0.5), expected_version=0)
        barrier = threading.Barrier(4)
        successes: list[int] = []
        conflicts: list[str] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            barrier.wait()
            try:
                res = self.svc.deploy_experiment(
                    _sample_spec(0.1 * (idx + 1)),
                    expected_version=1,
                    operator=f"worker-{idx}",
                )
                with lock:
                    successes.append(res.state_version)
            except OptimisticLockConflictError as exc:
                with lock:
                    conflicts.append(str(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(successes, [2])
        self.assertEqual(len(conflicts), 3)
        head = self.svc.get_experiment("exp_rx_recall_v3")
        assert head is not None
        self.assertEqual(head.version_num, 2)

    def test_stale_expected_version_raises_optimistic_conflict(self) -> None:
        self.svc.deploy_experiment(_sample_spec(0.5), expected_version=0)
        with self.assertRaises(OptimisticLockConflictError):
            self.svc.deploy_experiment(_sample_spec(0.4), expected_version=0)

    def test_broadcast_delivers_config_hash_to_multiple_listeners(self) -> None:
        """State transitions broadcast identical config_hash to all subscribed listeners."""
        inbox_a: list[ConfigEpochBroadcast] = []
        inbox_b: list[ConfigEpochBroadcast] = []
        inbox_c: list[ConfigEpochBroadcast] = []
        self.svc.subscribe(inbox_a.append)
        self.svc.subscribe(inbox_b.append)
        self.svc.subscribe(inbox_c.append)

        b1 = self.svc.deploy_experiment(_sample_spec(0.5), expected_version=0)
        b2 = self.svc.trip_to_baseline("exp_rx_recall_v3", expected_version=1)

        for inbox in (inbox_a, inbox_b, inbox_c):
            self.assertEqual(len(inbox), 2)
            self.assertEqual(inbox[0].config_hash, b1.config_hash)
            self.assertEqual(inbox[1].config_hash, b2.config_hash)
            self.assertEqual(inbox[1].global_config_hash, b2.global_config_hash)

    def test_rollback_missing_version_raises_state_error(self) -> None:
        self.svc.deploy_experiment(_sample_spec(0.5), expected_version=0)
        with self.assertRaises(ExperimentStateError):
            self.svc.rollback_to_version("exp_rx_recall_v3", target_version=99, expected_version=1)


if __name__ == "__main__":
    unittest.main()
