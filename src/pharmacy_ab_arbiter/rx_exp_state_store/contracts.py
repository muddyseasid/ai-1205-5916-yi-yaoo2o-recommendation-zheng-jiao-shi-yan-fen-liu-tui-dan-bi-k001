"""Public contracts for WAL-backed experiment state transitions and config_hash broadcasts."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Callable, Protocol


class ExperimentStateError(ValueError):
    """Raised when experiment deployment or state transition payloads are invalid."""


class DeployConflictError(ExperimentStateError):
    """Raised when a deploy collides on layer salt or layer occupancy; old version retained."""

    def __init__(
        self,
        message: str,
        conflict_kind: str,
        conflicting_experiment_id: str | None = None,
    ) -> None:
        self.conflict_kind = conflict_kind
        self.conflicting_experiment_id = conflicting_experiment_id
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ExperimentDeploySpec:
    """Validated experiment specification queued for WAL epoch deployment."""

    experiment_id: str
    layer_id: str
    layer_salt: str
    baseline_variant: str
    variants: tuple[dict[str, Any], ...]
    guardrail: dict[str, Any]
    bucket_unit: str = "patient"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ExperimentDeploySpec":
        exp_id = str(raw.get("experiment_id", "")).strip()
        layer_id = str(raw.get("layer_id", "")).strip()
        layer_salt = str(raw.get("layer_salt", "")).strip()
        baseline = str(raw.get("baseline_variant", "")).strip()
        if not exp_id or not layer_id or not layer_salt or not baseline:
            raise ExperimentStateError(
                "experiment_id, layer_id, layer_salt, and baseline_variant must be non-empty"
            )
        bucket_unit = str(raw.get("bucket_unit", "patient")).strip().lower() or "patient"
        if bucket_unit not in ("patient", "pharmacy"):
            raise ExperimentStateError(
                f"bucket_unit must be 'patient' or 'pharmacy', got '{bucket_unit}'"
            )
        variants = tuple(dict(item) for item in raw.get("variants", []))
        if not variants:
            raise ExperimentStateError(f"Experiment '{exp_id}' requires at least one variant")
        return cls(
            experiment_id=exp_id,
            layer_id=layer_id,
            layer_salt=layer_salt,
            baseline_variant=baseline,
            variants=variants,
            guardrail=dict(raw.get("guardrail", {})),
            bucket_unit=bucket_unit,
        )


@dataclass(frozen=True, slots=True)
class ExperimentEpochSnapshot:
    """Persisted WAL snapshot of an experiment head and epoch record."""

    experiment_id: str
    layer_id: str
    layer_salt: str
    baseline_variant: str
    version_num: int
    state: str
    config_hash: str
    allocations: dict[str, Any]
    guardrail: dict[str, Any]
    updated_at: str
    bucket_unit: str = "patient"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ConfigEpochBroadcast:
    """Event emitted to downstream modules whenever WAL commits a new config_hash."""

    experiment_id: str
    layer_id: str
    layer_salt: str
    baseline_variant: str
    state_version: int
    state: str
    config_hash: str
    global_config_hash: str
    allocations: dict[str, Any]
    guardrail: dict[str, Any]
    event_kind: str
    reason: str
    updated_at: str
    bucket_unit: str = "patient"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ConfigListener(Protocol):
    """Protocol implemented by downstream modules consuming config_hash epoch updates."""

    def on_config_epoch(self, broadcast: ConfigEpochBroadcast) -> None: ...


ConfigCallback = Callable[[ConfigEpochBroadcast], None]
