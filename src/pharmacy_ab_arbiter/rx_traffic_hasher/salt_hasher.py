"""Stateless SHA-256 salted bucket mapper ensuring batch=1 vs batch=N strict parity."""

from __future__ import annotations

import hashlib
import unicodedata
from typing import Sequence

from .contracts import (
    BUCKET_UNIT_PHARMACY,
    VALID_BUCKET_UNITS,
    BucketMappingResult,
    LayerBucketSpec,
    SlotRangeSpec,
    TrafficHashError,
    TrafficHashRequest,
)


def normalize_hash_key(raw_key: str) -> str:
    """Canonicalize patient or pharmacy token with NFC normalization and whitespace stripping."""
    cleaned = unicodedata.normalize("NFC", raw_key).strip()
    if not cleaned:
        raise TrafficHashError("Hash key must not be blank after normalization")
    return cleaned


def validate_layer_spec(layer: LayerBucketSpec) -> None:
    """Ensure layer salt is non-empty, bucket unit is known, and slots partition [0, total_bps)."""
    if not layer.layer_id.strip() or not layer.layer_salt.strip():
        raise TrafficHashError("layer_id and layer_salt must be non-empty")
    if layer.bucket_unit not in VALID_BUCKET_UNITS:
        raise TrafficHashError(
            f"Layer '{layer.layer_id}' bucket_unit must be one of {VALID_BUCKET_UNITS}, "
            f"got '{layer.bucket_unit}'"
        )
    if layer.total_bps <= 0:
        raise TrafficHashError(f"total_bps must be positive, got {layer.total_bps}")
    if not layer.slot_ranges:
        raise TrafficHashError(f"Layer '{layer.layer_id}' has no slot ranges")
    ordered = sorted(layer.slot_ranges, key=lambda item: (item.start_bps, item.end_bps))
    cursor = 0
    for item in ordered:
        if item.start_bps != cursor or item.end_bps < item.start_bps:
            raise TrafficHashError(
                f"Malformed slot range [{item.start_bps}, {item.end_bps}) in layer '{layer.layer_id}'"
            )
        cursor = item.end_bps
    if cursor != layer.total_bps:
        raise TrafficHashError(
            f"Layer '{layer.layer_id}' slot coverage {cursor} != total_bps {layer.total_bps}"
        )


def compute_salted_bucket_slot(
    patient_token: str,
    layer_id: str,
    layer_salt: str,
    total_bps: int = 10_000,
) -> tuple[int, str]:
    """Map (patient_token, layer_id, layer_salt) to [0, total_bps) purely via SHA-256."""
    norm_token = normalize_hash_key(patient_token)
    norm_layer = normalize_hash_key(layer_id)
    norm_salt = normalize_hash_key(layer_salt)
    if total_bps <= 0:
        raise TrafficHashError(f"total_bps must be positive, got {total_bps}")
    material = f"{norm_salt}|{norm_layer}|{norm_token}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    raw_u64 = int.from_bytes(digest[:8], byteorder="big", signed=False)
    slot = raw_u64 % total_bps
    return slot, digest[:6].hex()


def lookup_variant_for_slot(slot: int, ranges: Sequence[SlotRangeSpec]) -> str:
    """Resolve the winning variant for a slot via contiguous range matching."""
    for item in ranges:
        if item.contains(slot):
            return item.variant_id
    raise TrafficHashError(f"No variant covers bucket slot {slot}")


def resolve_hash_key(request: TrafficHashRequest, bucket_unit: str) -> str:
    """Pick the bucketing hash key: patient token or pharmacy id per layer bucket_unit."""
    if bucket_unit == BUCKET_UNIT_PHARMACY:
        return normalize_hash_key(request.pharmacy_id)
    return normalize_hash_key(request.patient_token)


def map_single_request(
    request: TrafficHashRequest,
    layer: LayerBucketSpec,
) -> BucketMappingResult:
    """Statelessly map a single request to its orthogonal layer bucket."""
    validate_layer_spec(layer)
    norm_token = normalize_hash_key(request.patient_token)
    hash_key = resolve_hash_key(request, layer.bucket_unit)
    slot, prefix = compute_salted_bucket_slot(
        patient_token=hash_key,
        layer_id=layer.layer_id,
        layer_salt=layer.layer_salt,
        total_bps=layer.total_bps,
    )
    variant_id = lookup_variant_for_slot(slot, layer.slot_ranges)
    return BucketMappingResult(
        request_id=request.request_id,
        patient_token=norm_token,
        experiment_id=layer.experiment_id,
        layer_id=layer.layer_id,
        bucket_slot=slot,
        variant_id=variant_id,
        digest_prefix=prefix,
        bucket_unit=layer.bucket_unit,
        hash_key=hash_key,
    )


def map_batch_requests(
    requests: Sequence[TrafficHashRequest],
    layer: LayerBucketSpec,
) -> list[BucketMappingResult]:
    """Map a batch of N requests without any batch-level state, guaranteeing batch=1 parity."""
    validate_layer_spec(layer)
    return [map_single_request(req, layer) for req in requests]
