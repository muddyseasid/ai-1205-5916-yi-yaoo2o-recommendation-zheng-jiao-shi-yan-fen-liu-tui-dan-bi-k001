"""Service facade for WAL experiment versioning and downstream config_hash broadcasting."""

from __future__ import annotations

from typing import Any

from ..bucket_budget_splitter import BucketBudgetAllocation, BucketBudgetService
from ..core import RxWalDatabase
from .contracts import (
    ConfigCallback,
    ConfigEpochBroadcast,
    ConfigListener,
    ExperimentDeploySpec,
    ExperimentEpochSnapshot,
    ExperimentStateError,
)
from .exp_wal_store import ExpWalStore


class RxExpStateService:
    """Manages experiment lifecycles in SQLite WAL and broadcasts config_hash updates."""

    def __init__(
        self,
        db: RxWalDatabase,
        budget_service: BucketBudgetService | None = None,
    ) -> None:
        self.db = db
        self.store = ExpWalStore(db)
        self.budget_service = budget_service or BucketBudgetService()
        self._listeners: list[ConfigCallback] = []

    def subscribe(self, listener: ConfigListener | ConfigCallback) -> None:
        """Register a downstream module listener to receive config_hash epoch broadcasts."""
        callback: ConfigCallback
        if hasattr(listener, "on_config_epoch"):
            callback = listener.on_config_epoch  # type: ignore[assignment]
        else:
            callback = listener  # type: ignore[assignment]
        if callback not in self._listeners:
            self._listeners.append(callback)

    def _emit_broadcast(
        self,
        snapshot: ExperimentEpochSnapshot,
        event_kind: str,
        reason: str,
    ) -> ConfigEpochBroadcast:
        global_hash = self.store.compute_global_config_hash()
        broadcast = ConfigEpochBroadcast(
            experiment_id=snapshot.experiment_id,
            layer_id=snapshot.layer_id,
            layer_salt=snapshot.layer_salt,
            baseline_variant=snapshot.baseline_variant,
            state_version=snapshot.version_num,
            state=snapshot.state,
            config_hash=snapshot.config_hash,
            global_config_hash=global_hash,
            allocations=snapshot.allocations,
            guardrail=snapshot.guardrail,
            event_kind=event_kind,
            reason=reason,
            updated_at=snapshot.updated_at,
            bucket_unit=snapshot.bucket_unit,
        )
        for callback in list(self._listeners):
            callback(broadcast)
        return broadcast

    def deploy_experiment(
        self,
        spec: ExperimentDeploySpec | dict[str, Any],
        expected_version: int = 0,
        operator: str = "system_deployer",
        reason: str = "deploy_experiment_epoch",
    ) -> ConfigEpochBroadcast:
        """Allocate conservative 10,000-bps slots, persist via BEGIN IMMEDIATE, and broadcast."""
        parsed = spec if isinstance(spec, ExperimentDeploySpec) else ExperimentDeploySpec.from_dict(spec)
        allocation = self.budget_service.allocate_from_specs(
            layer_id=parsed.layer_id,
            raw_variants=parsed.variants,
            baseline_variant=parsed.baseline_variant,
        )
        snapshot = self.store.upsert_with_optimistic_lock(
            experiment_id=parsed.experiment_id,
            layer_id=parsed.layer_id,
            layer_salt=parsed.layer_salt,
            baseline_variant=parsed.baseline_variant,
            allocation=allocation,
            guardrail=parsed.guardrail,
            new_state="ACTIVE",
            expected_version=expected_version,
            operator=operator,
            reason=reason,
            bucket_unit=parsed.bucket_unit,
        )
        return self._emit_broadcast(snapshot, event_kind="DEPLOY", reason=reason)

    def trip_to_baseline(
        self,
        experiment_id: str,
        expected_version: int | None = None,
        operator: str = "refund_spike_breaker",
        reason: str = "refund_spike_auto_circuit_break",
    ) -> ConfigEpochBroadcast:
        """Cut experiment traffic 100% back to baseline via optimistic lock and broadcast."""
        current = self.store.get_experiment(experiment_id)
        if current is None:
            raise ExperimentStateError(f"Unknown experiment '{experiment_id}'")
        target_expected = current.version_num if expected_version is None else expected_version
        curr_alloc = BucketBudgetAllocation.from_dict(current.allocations)
        baseline_alloc = self.budget_service.build_baseline_cutover(curr_alloc)
        snapshot = self.store.upsert_with_optimistic_lock(
            experiment_id=current.experiment_id,
            layer_id=current.layer_id,
            layer_salt=current.layer_salt,
            baseline_variant=current.baseline_variant,
            allocation=baseline_alloc,
            guardrail=current.guardrail,
            new_state="TRIPPED",
            expected_version=target_expected,
            operator=operator,
            reason=reason,
            bucket_unit=current.bucket_unit,
        )
        return self._emit_broadcast(snapshot, event_kind="CIRCUIT_TRIP", reason=reason)

    def rollback_to_version(
        self,
        experiment_id: str,
        target_version: int,
        expected_version: int,
        operator: str = "sre_operator",
        reason: str = "manual_epoch_rollback",
    ) -> ConfigEpochBroadcast:
        """Restore a historical epoch configuration under BEGIN IMMEDIATE optimistic lock."""
        current = self.store.get_experiment(experiment_id)
        if current is None:
            raise ExperimentStateError(f"Unknown experiment '{experiment_id}'")
        history = self.store.get_epoch_history(experiment_id)
        target_epoch = next((row for row in history if row["version_num"] == target_version), None)
        if target_epoch is None:
            raise ExperimentStateError(
                f"Target version {target_version} not found for experiment '{experiment_id}'"
            )
        restored_alloc = BucketBudgetAllocation.from_dict(target_epoch["allocations"])
        self.budget_service.verify_allocation(restored_alloc)
        snapshot = self.store.upsert_with_optimistic_lock(
            experiment_id=current.experiment_id,
            layer_id=current.layer_id,
            layer_salt=current.layer_salt,
            baseline_variant=current.baseline_variant,
            allocation=restored_alloc,
            guardrail=dict(target_epoch["guardrail"]),
            new_state="ROLLED_BACK",
            expected_version=expected_version,
            operator=operator,
            reason=reason,
            bucket_unit=str(target_epoch.get("bucket_unit", current.bucket_unit)),
        )
        return self._emit_broadcast(snapshot, event_kind="ROLLBACK", reason=reason)

    def get_experiment(self, experiment_id: str) -> ExperimentEpochSnapshot | None:
        return self.store.get_experiment(experiment_id)

    def list_experiments(self) -> list[ExperimentEpochSnapshot]:
        return self.store.list_experiments()

    def get_epoch_history(self, experiment_id: str) -> list[dict[str, Any]]:
        return self.store.get_epoch_history(experiment_id)

    def get_global_config_hash(self) -> str:
        return self.store.compute_global_config_hash()
