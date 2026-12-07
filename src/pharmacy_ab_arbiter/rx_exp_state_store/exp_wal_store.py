"""SQLite WAL BEGIN IMMEDIATE optimistic-lock store for experiment epochs."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..bucket_budget_splitter import BucketBudgetAllocation
from ..core import (
    OptimisticLockConflictError,
    RxWalDatabase,
    canonical_config_hash,
    utc_now_iso,
)
from .contracts import (
    DeployConflictError,
    ExperimentEpochSnapshot,
    ExperimentStateError,
)


def compute_epoch_config_hash(
    experiment_id: str,
    layer_id: str,
    layer_salt: str,
    state: str,
    allocations: dict[str, Any],
    guardrail: dict[str, Any],
    bucket_unit: str = "patient",
) -> str:
    """Derive deterministic SHA-256 config_hash over experiment routing and guardrail state.

    bucket_unit participates in the fingerprint so that any bucketing-rule change
    (patient <-> pharmacy) invalidates previously issued config hashes.
    """
    return canonical_config_hash(
        {
            "experiment_id": experiment_id,
            "layer_id": layer_id,
            "layer_salt": layer_salt,
            "state": state,
            "allocations": allocations,
            "guardrail": guardrail,
            "bucket_unit": bucket_unit,
        }
    )


def _row_to_snapshot(row: sqlite3.Row) -> ExperimentEpochSnapshot:
    return ExperimentEpochSnapshot(
        experiment_id=str(row["experiment_id"]),
        layer_id=str(row["layer_id"]),
        layer_salt=str(row["layer_salt"]),
        baseline_variant=str(row["baseline_variant"]),
        version_num=int(row["current_version"]),
        state=str(row["state"]),
        config_hash=str(row["config_hash"]),
        allocations=json.loads(str(row["allocations_json"])),
        guardrail=json.loads(str(row["guardrail_json"])),
        updated_at=str(row["updated_at"]),
        bucket_unit=str(row["bucket_unit"]) if "bucket_unit" in row.keys() else "patient",
    )


class ExpWalStore:
    """Low-level SQLite WAL store enforcing BEGIN IMMEDIATE optimistic concurrency."""

    def __init__(self, db: RxWalDatabase) -> None:
        self.db = db

    def get_experiment(self, experiment_id: str) -> ExperimentEpochSnapshot | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM rx_experiment_head WHERE experiment_id = ?;",
                (experiment_id,),
            ).fetchone()
        return _row_to_snapshot(row) if row is not None else None

    def list_experiments(self) -> list[ExperimentEpochSnapshot]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM rx_experiment_head ORDER BY layer_id ASC, experiment_id ASC;"
            ).fetchall()
        return [_row_to_snapshot(row) for row in rows]

    def get_epoch_history(self, experiment_id: str) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT experiment_id, version_num, layer_id, state, config_hash,
                       allocations_json, guardrail_json, operator, reason, created_at,
                       bucket_unit
                FROM rx_experiment_epochs
                WHERE experiment_id = ?
                ORDER BY version_num DESC;
                """,
                (experiment_id,),
            ).fetchall()
        return [
            {
                "experiment_id": str(row["experiment_id"]),
                "version_num": int(row["version_num"]),
                "layer_id": str(row["layer_id"]),
                "state": str(row["state"]),
                "config_hash": str(row["config_hash"]),
                "allocations": json.loads(str(row["allocations_json"])),
                "guardrail": json.loads(str(row["guardrail_json"])),
                "operator": str(row["operator"]),
                "reason": str(row["reason"]),
                "created_at": str(row["created_at"]),
                "bucket_unit": str(row["bucket_unit"]) if "bucket_unit" in row.keys() else "patient",
            }
            for row in rows
        ]

    def compute_global_config_hash(self) -> str:
        """Compute aggregate config_hash across all active/tripped experiment heads."""
        snapshots = self.list_experiments()
        material = [
            {
                "experiment_id": item.experiment_id,
                "version_num": item.version_num,
                "state": item.state,
                "config_hash": item.config_hash,
            }
            for item in snapshots
        ]
        return canonical_config_hash({"epochs": material})

    @staticmethod
    def _assert_no_deploy_conflict(
        conn: sqlite3.Connection,
        experiment_id: str,
        layer_id: str,
        layer_salt: str,
    ) -> None:
        """Reject salt collisions across layers and foreign experiments occupying a layer.

        Runs inside the BEGIN IMMEDIATE transaction so concurrent deploys serialize:
        the loser observes the winner's committed row and is rejected, leaving the
        previously committed version untouched.
        """
        rows = conn.execute(
            "SELECT experiment_id, layer_id, layer_salt FROM rx_experiment_head "
            "WHERE experiment_id != ?;",
            (experiment_id,),
        ).fetchall()
        for row in rows:
            other_exp = str(row["experiment_id"])
            other_layer = str(row["layer_id"])
            other_salt = str(row["layer_salt"])
            if other_layer == layer_id:
                raise DeployConflictError(
                    f"Layer '{layer_id}' is already occupied by experiment "
                    f"'{other_exp}'; deploy of '{experiment_id}' rejected and old version retained",
                    conflict_kind="LAYER_OCCUPIED",
                    conflicting_experiment_id=other_exp,
                )
            if other_salt == layer_salt:
                raise DeployConflictError(
                    f"layer_salt '{layer_salt}' collides with experiment "
                    f"'{other_exp}' on layer '{other_layer}'; orthogonal layers must use distinct salts",
                    conflict_kind="SALT_COLLISION",
                    conflicting_experiment_id=other_exp,
                )

    def upsert_with_optimistic_lock(
        self,
        experiment_id: str,
        layer_id: str,
        layer_salt: str,
        baseline_variant: str,
        allocation: BucketBudgetAllocation,
        guardrail: dict[str, Any],
        new_state: str,
        expected_version: int,
        operator: str,
        reason: str,
        bucket_unit: str = "patient",
    ) -> ExperimentEpochSnapshot:
        """Atomically create or advance an experiment epoch inside BEGIN IMMEDIATE."""
        if expected_version < 0:
            raise ExperimentStateError(f"expected_version must be >= 0, got {expected_version}")
        alloc_dict = allocation.to_dict()
        alloc_json = json.dumps(alloc_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        guard_json = json.dumps(guardrail, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        config_hash = compute_epoch_config_hash(
            experiment_id=experiment_id,
            layer_id=layer_id,
            layer_salt=layer_salt,
            state=new_state,
            allocations=alloc_dict,
            guardrail=guardrail,
            bucket_unit=bucket_unit,
        )
        now = utc_now_iso()

        with self.db.begin_immediate() as conn:
            self._assert_no_deploy_conflict(conn, experiment_id, layer_id, layer_salt)
            existing = conn.execute(
                "SELECT current_version FROM rx_experiment_head WHERE experiment_id = ?;",
                (experiment_id,),
            ).fetchone()

            if existing is None:
                if expected_version != 0:
                    raise OptimisticLockConflictError(experiment_id, expected_version, None)
                next_version = 1
                conn.execute(
                    """
                    INSERT INTO rx_experiment_head (
                        experiment_id, layer_id, layer_salt, baseline_variant,
                        current_version, state, config_hash, allocations_json,
                        guardrail_json, updated_at, bucket_unit
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        experiment_id,
                        layer_id,
                        layer_salt,
                        baseline_variant,
                        next_version,
                        new_state,
                        config_hash,
                        alloc_json,
                        guard_json,
                        now,
                        bucket_unit,
                    ),
                )
            else:
                actual_version = int(existing["current_version"])
                if actual_version != expected_version:
                    raise OptimisticLockConflictError(experiment_id, expected_version, actual_version)
                next_version = actual_version + 1
                cursor = conn.execute(
                    """
                    UPDATE rx_experiment_head
                    SET layer_id = ?,
                        layer_salt = ?,
                        baseline_variant = ?,
                        current_version = ?,
                        state = ?,
                        config_hash = ?,
                        allocations_json = ?,
                        guardrail_json = ?,
                        updated_at = ?,
                        bucket_unit = ?
                    WHERE experiment_id = ? AND current_version = ?;
                    """,
                    (
                        layer_id,
                        layer_salt,
                        baseline_variant,
                        next_version,
                        new_state,
                        config_hash,
                        alloc_json,
                        guard_json,
                        now,
                        bucket_unit,
                        experiment_id,
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise OptimisticLockConflictError(experiment_id, expected_version, actual_version)

            conn.execute(
                """
                INSERT INTO rx_experiment_epochs (
                    experiment_id, version_num, layer_id, state, config_hash,
                    allocations_json, guardrail_json, operator, reason, created_at,
                    bucket_unit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    experiment_id,
                    next_version,
                    layer_id,
                    new_state,
                    config_hash,
                    alloc_json,
                    guard_json,
                    operator,
                    reason,
                    now,
                    bucket_unit,
                ),
            )

            updated_row = conn.execute(
                "SELECT * FROM rx_experiment_head WHERE experiment_id = ?;",
                (experiment_id,),
            ).fetchone()

        assert updated_row is not None
        return _row_to_snapshot(updated_row)
