"""Public contracts for AB assignment verdicts, SRM alerts, and rollback vouchers."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class AuditTrailError(ValueError):
    """Raised when audit ledger records or snapshot exports are invalid."""


@dataclass(frozen=True, slots=True)
class AuditLedgerEntry:
    """Single immutable audit ledger record persisted in SQLite WAL."""

    audit_id: str
    record_kind: str
    experiment_id: str
    layer_id: str
    config_hash: str
    state_version: int
    payload: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BreakerRollbackVoucher:
    """Cryptographically hashed rollback voucher emitted when refund spike trips breaker."""

    voucher_id: str
    experiment_id: str
    window_id: str
    offending_variant: str | None
    peak_refund_rate: float
    baseline_refund_rate: float
    refund_delta: float
    pre_config_hash: str
    post_config_hash: str
    post_state_version: int
    reason: str
    issued_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
