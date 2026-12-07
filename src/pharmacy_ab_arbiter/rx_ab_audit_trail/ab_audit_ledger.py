"""SQLite WAL audit ledger writer, query engine, and atomic JSON snapshot exporter."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from ..core import RxWalDatabase, atomic_write_json, utc_now_iso
from .contracts import AuditLedgerEntry, AuditTrailError


def generate_audit_id(prefix: str) -> str:
    """Generate a unique traceable audit identifier."""
    clean_prefix = prefix.strip().lower() or "aud"
    return f"{clean_prefix}-{uuid.uuid4().hex[:16]}"


class AbAuditLedgerStore:
    """Low-level WAL ledger persistence and atomic JSON export manager."""

    def __init__(self, db: RxWalDatabase) -> None:
        self.db = db

    def append_record(
        self,
        record_kind: str,
        experiment_id: str,
        layer_id: str,
        config_hash: str,
        state_version: int,
        payload: dict[str, Any],
        audit_id: str | None = None,
    ) -> AuditLedgerEntry:
        """Persist a single audit entry atomically inside SQLite BEGIN IMMEDIATE."""
        if not record_kind.strip():
            raise AuditTrailError("record_kind must be non-empty")
        entry_id = audit_id or generate_audit_id(record_kind[:8])
        created_at = utc_now_iso()
        serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self.db.begin_immediate() as conn:
            conn.execute(
                """
                INSERT INTO rx_ab_audit_ledger (
                    audit_id, record_kind, experiment_id, layer_id,
                    config_hash, state_version, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    entry_id,
                    record_kind,
                    experiment_id,
                    layer_id,
                    config_hash,
                    int(state_version),
                    serialized,
                    created_at,
                ),
            )
        return AuditLedgerEntry(
            audit_id=entry_id,
            record_kind=record_kind,
            experiment_id=experiment_id,
            layer_id=layer_id,
            config_hash=config_hash,
            state_version=int(state_version),
            payload=payload,
            created_at=created_at,
        )

    def fetch_recent(
        self,
        limit: int = 50,
        record_kind: str | None = None,
        experiment_id: str | None = None,
    ) -> list[AuditLedgerEntry]:
        """Query recent audit records ordered newest-first."""
        safe_limit = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if record_kind:
            clauses.append("record_kind = ?")
            params.append(record_kind)
        if experiment_id:
            clauses.append("experiment_id = ?")
            params.append(experiment_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT audit_id, record_kind, experiment_id, layer_id, config_hash, "
            f"state_version, payload_json, created_at FROM rx_ab_audit_ledger {where_sql} "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?;"
        )
        params.append(safe_limit)
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            AuditLedgerEntry(
                audit_id=str(row["audit_id"]),
                record_kind=str(row["record_kind"]),
                experiment_id=str(row["experiment_id"]),
                layer_id=str(row["layer_id"]),
                config_hash=str(row["config_hash"]),
                state_version=int(row["state_version"]),
                payload=json.loads(str(row["payload_json"])),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def count_by_kind(self) -> dict[str, int]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT record_kind, COUNT(*) AS cnt FROM rx_ab_audit_ledger GROUP BY record_kind;"
            ).fetchall()
        return {str(row["record_kind"]): int(row["cnt"]) for row in rows}

    def export_snapshot_json(
        self,
        target_path: Path | str,
        global_config_hash: str,
        limit: int = 200,
    ) -> Path:
        """Atomically export recent audit records and counts to JSON via tempfile + os.replace."""
        entries = self.fetch_recent(limit=limit)
        bundle = {
            "exported_at": utc_now_iso(),
            "global_config_hash": global_config_hash,
            "counts_by_kind": self.count_by_kind(),
            "entries": [item.to_dict() for item in entries],
        }
        return atomic_write_json(target_path, bundle)
