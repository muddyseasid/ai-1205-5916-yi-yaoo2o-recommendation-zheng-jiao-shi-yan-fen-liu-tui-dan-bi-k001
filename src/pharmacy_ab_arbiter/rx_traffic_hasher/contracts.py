"""Public contracts for stateless SHA-256 salted experiment bucketing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class TrafficHashError(ValueError):
    """Raised when traffic hashing inputs or layer slot boundaries are malformed."""


@dataclass(frozen=True, slots=True)
class SlotRangeSpec:
    """Contiguous slot range [start_bps, end_bps) for a variant within a layer."""

    variant_id: str
    start_bps: int
    end_bps: int

    def contains(self, slot: int) -> bool:
        return self.start_bps <= slot < self.end_bps

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SlotRangeSpec":
        return cls(
            variant_id=str(raw["variant_id"]),
            start_bps=int(raw["start_bps"]),
            end_bps=int(raw["end_bps"]),
        )


@dataclass(frozen=True, slots=True)
class LayerBucketSpec:
    """Layer hashing specification binding salt and slot partitions."""

    experiment_id: str
    layer_id: str
    layer_salt: str
    total_bps: int
    slot_ranges: tuple[SlotRangeSpec, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "layer_id": self.layer_id,
            "layer_salt": self.layer_salt,
            "total_bps": self.total_bps,
            "slot_ranges": [item.to_dict() for item in self.slot_ranges],
        }


@dataclass(frozen=True, slots=True)
class TrafficHashRequest:
    """Normalized single traffic unit entering orthogonal AB hashing."""

    request_id: str
    patient_token: str
    pharmacy_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TrafficHashRequest":
        request_id = str(raw.get("request_id", "")).strip()
        patient_token = str(raw.get("patient_token", "")).strip()
        pharmacy_id = str(raw.get("pharmacy_id", "")).strip()
        if not request_id or not patient_token:
            raise TrafficHashError("request_id and patient_token must both be non-empty")
        return cls(
            request_id=request_id,
            patient_token=patient_token,
            pharmacy_id=pharmacy_id or "phm_unknown",
        )


@dataclass(frozen=True, slots=True)
class BucketMappingResult:
    """Deterministic SHA-256 salted bucketing result for one request in one layer."""

    request_id: str
    patient_token: str
    experiment_id: str
    layer_id: str
    bucket_slot: int
    variant_id: str
    digest_prefix: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
