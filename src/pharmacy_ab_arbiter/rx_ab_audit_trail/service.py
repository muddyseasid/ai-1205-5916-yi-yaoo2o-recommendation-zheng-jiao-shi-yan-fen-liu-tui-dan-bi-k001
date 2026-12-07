"""Service facade for recording AB verdicts, SRM alerts, rollback vouchers, and atomic exports."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import RxWalDatabase, utc_now_iso
from ..ortho_layer_router import OrthogonalRoutingVerdict
from ..refund_spike_breaker import BreakerDecision
from ..rx_exp_state_store import ConfigEpochBroadcast, RxExpStateService
from .ab_audit_ledger import AbAuditLedgerStore, generate_audit_id
from .contracts import AuditLedgerEntry, BreakerRollbackVoucher


class RxAbAuditTrailService:
    """Persists verifiable AB experiment audit artifacts and syncs WAL config_hash epochs."""

    def __init__(
        self,
        db: RxWalDatabase,
        state_service: RxExpStateService | None = None,
    ) -> None:
        self.db = db
        self.ledger = AbAuditLedgerStore(db)
        self.active_global_config_hash: str = "UNINITIALIZED"
        self._hashes_by_exp: dict[str, str] = {}
        if state_service is not None:
            self.sync_from_state_service(state_service)
            state_service.subscribe(self.on_config_epoch)

    def sync_from_state_service(self, state_service: RxExpStateService) -> str:
        for snap in state_service.list_experiments():
            self._hashes_by_exp[snap.experiment_id] = snap.config_hash
        self.active_global_config_hash = state_service.get_global_config_hash()
        return self.active_global_config_hash

    def on_config_epoch(self, broadcast: ConfigEpochBroadcast) -> None:
        """Record config_hash epoch transitions broadcast by RxExpStateService."""
        self._hashes_by_exp[broadcast.experiment_id] = broadcast.config_hash
        self.active_global_config_hash = broadcast.global_config_hash
        self.ledger.append_record(
            record_kind="CONFIG_EPOCH_SYNC",
            experiment_id=broadcast.experiment_id,
            layer_id=broadcast.layer_id,
            config_hash=broadcast.config_hash,
            state_version=broadcast.state_version,
            payload={
                "event_kind": broadcast.event_kind,
                "state": broadcast.state,
                "global_config_hash": broadcast.global_config_hash,
                "reason": broadcast.reason,
            },
        )

    def active_experiment_hashes(self) -> dict[str, str]:
        return dict(sorted(self._hashes_by_exp.items()))

    def record_routing_verdict(self, verdict: OrthogonalRoutingVerdict) -> AuditLedgerEntry:
        """Persist an orthogonal traffic assignment verdict slip."""
        lead = verdict.layer_decisions[0] if verdict.layer_decisions else None
        return self.ledger.append_record(
            record_kind="ASSIGNMENT_VERDICT",
            experiment_id=lead.experiment_id if lead else "MULTI_LAYER",
            layer_id=lead.layer_id if lead else "ORTHO_ALL",
            config_hash=verdict.global_config_hash,
            state_version=lead.state_version if lead else 0,
            payload=verdict.to_dict(),
        )

    def record_breaker_evaluation(
        self,
        decision: BreakerDecision,
        layer_id: str = "UNKNOWN_LAYER",
    ) -> tuple[AuditLedgerEntry, BreakerRollbackVoucher | None]:
        """Log guardrail evaluation, SRM alerts, and emit rollback voucher if circuit tripped."""
        if decision.is_srm_alert:
            self.ledger.append_record(
                record_kind="SRM_ALERT",
                experiment_id=decision.experiment_id,
                layer_id=layer_id,
                config_hash=decision.pre_config_hash,
                state_version=decision.post_state_version,
                payload={
                    "window_id": decision.window_id,
                    "srm_status": decision.srm_status,
                    "decision_reason": decision.decision_reason,
                },
            )

        voucher: BreakerRollbackVoucher | None = None
        if decision.triggered_rollback:
            voucher_id = generate_audit_id("rbv")
            voucher = BreakerRollbackVoucher(
                voucher_id=voucher_id,
                experiment_id=decision.experiment_id,
                window_id=decision.window_id,
                offending_variant=decision.offending_variant,
                peak_refund_rate=decision.peak_refund_rate,
                baseline_refund_rate=decision.baseline_refund_rate,
                refund_delta=decision.refund_delta,
                pre_config_hash=decision.pre_config_hash,
                post_config_hash=decision.post_config_hash,
                post_state_version=decision.post_state_version,
                reason=decision.decision_reason,
                issued_at=utc_now_iso(),
            )
            entry = self.ledger.append_record(
                record_kind="BREAKER_ROLLBACK_VOUCHER",
                experiment_id=decision.experiment_id,
                layer_id=layer_id,
                config_hash=decision.post_config_hash,
                state_version=decision.post_state_version,
                payload=voucher.to_dict(),
                audit_id=voucher_id,
            )
            return entry, voucher

        entry = self.ledger.append_record(
            record_kind="GUARDRAIL_CHECK",
            experiment_id=decision.experiment_id,
            layer_id=layer_id,
            config_hash=decision.post_config_hash,
            state_version=decision.post_state_version,
            payload=decision.to_dict(),
        )
        return entry, None

    def list_recent(
        self,
        limit: int = 50,
        record_kind: str | None = None,
        experiment_id: str | None = None,
    ) -> list[dict[str, Any]]:
        entries = self.ledger.fetch_recent(limit=limit, record_kind=record_kind, experiment_id=experiment_id)
        return [item.to_dict() for item in entries]

    def summary_counts(self) -> dict[str, int]:
        return self.ledger.count_by_kind()

    def export_audit_snapshot(self, target_path: Path | str, limit: int = 200) -> Path:
        return self.ledger.export_snapshot_json(
            target_path=target_path,
            global_config_hash=self.active_global_config_hash,
            limit=limit,
        )
