"""Service facade coordinating SRM telemetry, Softmax risk scoring, and WAL auto-rollback."""

from __future__ import annotations

from typing import Any

from ..core import RxWalDatabase, utc_now_iso
from ..rx_exp_state_store import ConfigEpochBroadcast, RxExpStateService
from ..srm_chi_inspector import SrmChiInspectorService
from .circuit_breaker import (
    advance_breaker_state,
    compute_severity_logits,
    stable_softmax,
)
from .contracts import (
    BreakerDecision,
    BreakerEvaluationRequest,
    BreakerPolicyConfig,
    BreakerStateError,
    BreakerStatusSnapshot,
)


class RefundSpikeBreakerService:
    """Monitors treatment refund spikes, trips to baseline on breach, and syncs config_hash."""

    def __init__(
        self,
        db: RxWalDatabase,
        srm_service: SrmChiInspectorService | None = None,
        state_service: RxExpStateService | None = None,
        default_policy: BreakerPolicyConfig | dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        self.srm_service = srm_service or SrmChiInspectorService()
        self.state_service = state_service
        if isinstance(default_policy, BreakerPolicyConfig):
            self.default_policy = default_policy
        elif isinstance(default_policy, dict):
            self.default_policy = BreakerPolicyConfig.from_dict(default_policy)
        else:
            self.default_policy = BreakerPolicyConfig()
        self._policies_by_exp: dict[str, BreakerPolicyConfig] = {}
        self._hashes_by_exp: dict[str, str] = {}
        self.active_global_config_hash: str = "UNINITIALIZED"
        if state_service is not None:
            self.sync_from_state_service(state_service)
            state_service.subscribe(self.on_config_epoch)

    def sync_from_state_service(self, state_service: RxExpStateService) -> str:
        """Pull active guardrail thresholds and config_hashes from WAL state store."""
        for snap in state_service.list_experiments():
            self._policies_by_exp[snap.experiment_id] = BreakerPolicyConfig.from_dict(snap.guardrail)
            self._hashes_by_exp[snap.experiment_id] = snap.config_hash
            self._ensure_breaker_row(snap.experiment_id, snap.config_hash)
        self.active_global_config_hash = state_service.get_global_config_hash()
        return self.active_global_config_hash

    def on_config_epoch(self, broadcast: ConfigEpochBroadcast) -> None:
        """Refresh guardrail policy and config_hash when RxExpStateService emits a new epoch."""
        self._policies_by_exp[broadcast.experiment_id] = BreakerPolicyConfig.from_dict(broadcast.guardrail)
        self._hashes_by_exp[broadcast.experiment_id] = broadcast.config_hash
        self.active_global_config_hash = broadcast.global_config_hash
        self._ensure_breaker_row(broadcast.experiment_id, broadcast.config_hash)
        if broadcast.event_kind in {"DEPLOY", "ROLLBACK"}:
            self._reset_state_on_deploy(broadcast.experiment_id, broadcast.config_hash)

    def _ensure_breaker_row(self, experiment_id: str, config_hash: str) -> None:
        now = utc_now_iso()
        with self.db.begin_immediate() as conn:
            row = conn.execute(
                "SELECT experiment_id FROM rx_breaker_state WHERE experiment_id = ?;",
                (experiment_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO rx_breaker_state (
                        experiment_id, breaker_state, consecutive_spikes, cooldown_remaining,
                        last_z_score, last_refund_delta, last_trip_prob, active_config_hash, updated_at
                    ) VALUES (?, 'CLOSED', 0, 0, 0.0, 0.0, 0.0, ?, ?);
                    """,
                    (experiment_id, config_hash, now),
                )
            else:
                conn.execute(
                    "UPDATE rx_breaker_state SET active_config_hash = ?, updated_at = ? WHERE experiment_id = ?;",
                    (config_hash, now, experiment_id),
                )

    def _reset_state_on_deploy(self, experiment_id: str, config_hash: str) -> None:
        now = utc_now_iso()
        with self.db.begin_immediate() as conn:
            conn.execute(
                """
                UPDATE rx_breaker_state
                SET breaker_state = 'CLOSED',
                    consecutive_spikes = 0,
                    cooldown_remaining = 0,
                    active_config_hash = ?,
                    updated_at = ?
                WHERE experiment_id = ?;
                """,
                (config_hash, now, experiment_id),
            )

    def get_status(self, experiment_id: str) -> BreakerStatusSnapshot:
        policy = self._policies_by_exp.get(experiment_id, self.default_policy)
        cfg_hash = self._hashes_by_exp.get(experiment_id, "UNBOUND")
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM rx_breaker_state WHERE experiment_id = ?;",
                (experiment_id,),
            ).fetchone()
        if row is None:
            return BreakerStatusSnapshot(
                experiment_id=experiment_id,
                breaker_state="CLOSED",
                consecutive_spikes=0,
                cooldown_remaining=0,
                active_config_hash=cfg_hash,
                policy=policy,
            )
        return BreakerStatusSnapshot(
            experiment_id=experiment_id,
            breaker_state=str(row["breaker_state"]),
            consecutive_spikes=int(row["consecutive_spikes"]),
            cooldown_remaining=int(row["cooldown_remaining"]),
            active_config_hash=str(row["active_config_hash"]),
            policy=policy,
        )

    def active_experiment_hashes(self) -> dict[str, str]:
        return dict(sorted(self._hashes_by_exp.items()))

    def calibrate_decision_probabilities(
        self,
        logits: list[float] | tuple[float, ...],
        temperature: float = 1.0,
    ) -> tuple[float, ...]:
        """Expose max-shifted Softmax calibration for extreme risk logits verification."""
        return stable_softmax(logits, temperature=temperature)

    def evaluate_window(
        self,
        request: BreakerEvaluationRequest | dict[str, Any],
    ) -> BreakerDecision:
        """Evaluate SRM + refund spike telemetry and trigger WAL baseline cutover on breach."""
        req = request if isinstance(request, BreakerEvaluationRequest) else BreakerEvaluationRequest.from_dict(request)
        if self.state_service is None:
            raise BreakerStateError("RefundSpikeBreakerService requires a bound RxExpStateService")

        exp_snap = self.state_service.get_experiment(req.experiment_id)
        if exp_snap is None:
            raise BreakerStateError(f"Unknown experiment '{req.experiment_id}'")

        policy = self._policies_by_exp.get(req.experiment_id, BreakerPolicyConfig.from_dict(exp_snap.guardrail))
        expected_bps = {
            str(sl["variant_id"]): int(sl["allocated_bps"])
            for sl in exp_snap.allocations.get("slices", [])
        }
        srm_report = self.srm_service.inspect_window(
            {
                "experiment_id": req.experiment_id,
                "window_id": req.window_id,
                "expected_bps_by_variant": expected_bps,
                "observed_by_variant": req.bucket_observations,
                "alpha": req.alpha,
                "bucket_unit": exp_snap.bucket_unit,
                "window_seq": req.window_seq,
            }
        )

        # Find highest refund rate among non-baseline treatment variants (with orders > 0)
        baseline_bucket = next(
            (b for b in srm_report.bucket_details if b.variant_id == exp_snap.baseline_variant),
            None,
        )
        baseline_rate = (
            baseline_bucket.refund_rate
            if baseline_bucket is not None and not baseline_bucket.is_empty_bucket
            else policy.baseline_refund_rate
        )

        treatment_buckets = [
            b
            for b in srm_report.bucket_details
            if b.variant_id != exp_snap.baseline_variant and b.order_count > 0
        ]
        if treatment_buckets:
            worst_bucket = max(treatment_buckets, key=lambda b: b.refund_rate)
            offending_variant: str | None = worst_bucket.variant_id
            peak_rate = worst_bucket.refund_rate
        else:
            offending_variant = None
            peak_rate = baseline_rate

        refund_delta = max(0.0, peak_rate - baseline_rate)
        welford_summary = self.srm_service.summarize_baseline_series(
            historical_values=req.historical_refund_rates or (baseline_rate,),
            current_value=peak_rate,
        )

        status_before = self.get_status(req.experiment_id)
        logits = compute_severity_logits(
            refund_delta=refund_delta,
            welford_z_score=welford_summary.z_score,
            is_srm_alert=srm_report.is_srm_alert,
            consecutive_spikes=status_before.consecutive_spikes + 1,
            policy=policy,
        )
        probs = stable_softmax(logits, temperature=policy.softmax_temperature)
        p_trip = probs[2]

        has_traffic = srm_report.total_orders > 0
        next_state, next_spikes, next_cooldown, should_trip, reason = advance_breaker_state(
            current_state=status_before.breaker_state,
            consecutive_spikes=status_before.consecutive_spikes,
            cooldown_remaining=status_before.cooldown_remaining,
            refund_delta=refund_delta,
            welford_z_score=welford_summary.z_score,
            trip_probability=p_trip,
            has_traffic=has_traffic,
            policy=policy,
        )

        pre_hash = exp_snap.config_hash
        post_hash = pre_hash
        post_version = exp_snap.version_num
        triggered_rollback = False

        if should_trip and exp_snap.state != "TRIPPED":
            broadcast = self.state_service.trip_to_baseline(
                experiment_id=req.experiment_id,
                expected_version=exp_snap.version_num,
                operator="refund_spike_breaker",
                reason=f"{reason}:{req.window_id}",
            )
            post_hash = broadcast.config_hash
            post_version = broadcast.state_version
            triggered_rollback = True

        now = utc_now_iso()
        with self.db.begin_immediate() as conn:
            conn.execute(
                """
                UPDATE rx_breaker_state
                SET breaker_state = ?,
                    consecutive_spikes = ?,
                    cooldown_remaining = ?,
                    last_z_score = ?,
                    last_refund_delta = ?,
                    last_trip_prob = ?,
                    active_config_hash = ?,
                    updated_at = ?
                WHERE experiment_id = ?;
                """,
                (
                    next_state,
                    next_spikes,
                    next_cooldown,
                    round(welford_summary.z_score, 6),
                    round(refund_delta, 6),
                    round(p_trip, 6),
                    post_hash,
                    now,
                    req.experiment_id,
                ),
            )

        return BreakerDecision(
            experiment_id=req.experiment_id,
            window_id=req.window_id,
            previous_state=status_before.breaker_state,
            next_state=next_state,
            triggered_rollback=triggered_rollback,
            offending_variant=offending_variant,
            peak_refund_rate=round(peak_rate, 6),
            baseline_refund_rate=round(baseline_rate, 6),
            refund_delta=round(refund_delta, 6),
            welford_z_score=round(welford_summary.z_score, 6),
            severity_logits=logits,
            severity_probabilities=(round(probs[0], 6), round(probs[1], 6), round(probs[2], 6)),
            srm_status=srm_report.srm_status,
            is_srm_alert=srm_report.is_srm_alert,
            pre_config_hash=pre_hash,
            post_config_hash=post_hash,
            post_state_version=post_version,
            decision_reason=reason,
            srm_conclusion=srm_report.conclusion,
            bucket_unit=exp_snap.bucket_unit,
        )
