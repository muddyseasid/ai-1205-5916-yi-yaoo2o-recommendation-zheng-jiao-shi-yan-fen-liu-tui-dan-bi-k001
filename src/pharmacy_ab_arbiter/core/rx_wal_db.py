"""SQLite WAL connection manager, BEGIN IMMEDIATE transaction guard, and atomic JSON utilities."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class OptimisticLockConflictError(RuntimeError):
    """Raised when a WAL experiment state transition encounters a stale version number."""

    def __init__(self, experiment_id: str, expected_version: int, actual_version: int | None) -> None:
        self.experiment_id = experiment_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Optimistic lock conflict for experiment '{experiment_id}': "
            f"expected version {expected_version}, actual version {actual_version}"
        )


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def default_db_path() -> Path:
    """Resolve the SQLite WAL database path from RX_AB_DB_PATH or workspace default."""
    env_path = os.environ.get("RX_AB_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return Path.cwd() / "var" / "pharmacy_ab.db"


def canonical_config_hash(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical sorted JSON."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def load_json_file(path: Path | str) -> Any:
    """Read and parse a UTF-8 JSON file."""
    target = Path(path)
    with target.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def atomic_write_json(target_path: Path | str, payload: Any) -> Path:
    """Write JSON atomically using a temporary file in the same directory and os.replace."""
    target = Path(target_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target


class RxWalDatabase:
    """Thread-safe SQLite WAL database wrapper supporting BEGIN IMMEDIATE transactions."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.Lock()
        self._initialized = False
        self.ensure_schema()

    def connect(self) -> sqlite3.Connection:
        """Create a SQLite connection configured for WAL concurrency."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        """Execute work inside an explicit SQLite BEGIN IMMEDIATE write transaction."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Open a short-lived read connection under WAL snapshot semantics."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        """Initialize WAL tables idempotently."""
        with self._init_lock:
            if self._initialized:
                return
            conn = self.connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS rx_experiment_head (
                        experiment_id TEXT PRIMARY KEY,
                        layer_id TEXT NOT NULL,
                        layer_salt TEXT NOT NULL,
                        baseline_variant TEXT NOT NULL,
                        current_version INTEGER NOT NULL,
                        state TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        allocations_json TEXT NOT NULL,
                        guardrail_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        bucket_unit TEXT NOT NULL DEFAULT 'patient'
                    );

                    CREATE TABLE IF NOT EXISTS rx_experiment_epochs (
                        epoch_pk INTEGER PRIMARY KEY AUTOINCREMENT,
                        experiment_id TEXT NOT NULL,
                        version_num INTEGER NOT NULL,
                        layer_id TEXT NOT NULL,
                        state TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        allocations_json TEXT NOT NULL,
                        guardrail_json TEXT NOT NULL,
                        operator TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        bucket_unit TEXT NOT NULL DEFAULT 'patient',
                        UNIQUE(experiment_id, version_num)
                    );

                    CREATE TABLE IF NOT EXISTS rx_breaker_state (
                        experiment_id TEXT PRIMARY KEY,
                        breaker_state TEXT NOT NULL,
                        consecutive_spikes INTEGER NOT NULL,
                        cooldown_remaining INTEGER NOT NULL,
                        last_z_score REAL NOT NULL,
                        last_refund_delta REAL NOT NULL,
                        last_trip_prob REAL NOT NULL,
                        active_config_hash TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS rx_ab_audit_ledger (
                        audit_id TEXT PRIMARY KEY,
                        record_kind TEXT NOT NULL,
                        experiment_id TEXT NOT NULL,
                        layer_id TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        state_version INTEGER NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_rx_audit_kind_time
                        ON rx_ab_audit_ledger(record_kind, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_rx_epochs_exp_ver
                        ON rx_experiment_epochs(experiment_id, version_num DESC);
                    """
                )
                self._ensure_column(conn, "rx_experiment_head", "bucket_unit", "TEXT NOT NULL DEFAULT 'patient'")
                self._ensure_column(conn, "rx_experiment_epochs", "bucket_unit", "TEXT NOT NULL DEFAULT 'patient'")
            finally:
                conn.close()
            self._initialized = True

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        """Idempotently add a column to a pre-existing table (schema migration)."""
        cols = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table});").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl};")

    def health_probe(self) -> dict[str, Any]:
        """Verify WAL mode and report database table counts."""
        with self.read_connection() as conn:
            mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
            exp_count = conn.execute("SELECT COUNT(*) AS cnt FROM rx_experiment_head;").fetchone()["cnt"]
            audit_count = conn.execute("SELECT COUNT(*) AS cnt FROM rx_ab_audit_ledger;").fetchone()["cnt"]
        return {
            "db_path": str(self.db_path),
            "journal_mode": str(mode_row[0]).upper() if mode_row else "UNKNOWN",
            "experiments_count": int(exp_count),
            "audit_records_count": int(audit_count),
        }
