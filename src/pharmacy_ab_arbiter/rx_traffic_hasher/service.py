"""Service facade for orthogonal SHA-256 salted traffic bucketing."""

from __future__ import annotations

from collections import Counter
from typing import Any, Sequence

from .contracts import (
    BucketMappingResult,
    LayerBucketSpec,
    SlotRangeSpec,
    TrafficHashError,
    TrafficHashRequest,
)
from .salt_hasher import (
    compute_salted_bucket_slot,
    map_batch_requests,
    map_single_request,
    validate_layer_spec,
)


class RxTrafficHasherService:
    """High-level service for deterministic single and batch orthogonal AB bucketing."""

    def build_layer_spec(
        self,
        experiment_id: str,
        layer_id: str,
        layer_salt: str,
        slices: Sequence[dict[str, Any]],
        total_bps: int = 10_000,
        bucket_unit: str = "patient",
    ) -> LayerBucketSpec:
        """Construct and validate a LayerBucketSpec from serialized slice definitions."""
        ranges = tuple(
            SlotRangeSpec(
                variant_id=str(item["variant_id"]),
                start_bps=int(item["start_bps"]),
                end_bps=int(item["end_bps"]),
            )
            for item in slices
        )
        spec = LayerBucketSpec(
            experiment_id=experiment_id,
            layer_id=layer_id,
            layer_salt=layer_salt,
            total_bps=total_bps,
            slot_ranges=ranges,
            bucket_unit=str(bucket_unit).strip().lower() or "patient",
        )
        validate_layer_spec(spec)
        return spec

    def assign_single(
        self,
        request: TrafficHashRequest | dict[str, Any],
        layer: LayerBucketSpec,
    ) -> BucketMappingResult:
        """Map one request (batch=1) deterministically into a layer variant."""
        req_obj = request if isinstance(request, TrafficHashRequest) else TrafficHashRequest.from_dict(request)
        return map_single_request(req_obj, layer)

    def assign_batch(
        self,
        requests: Sequence[TrafficHashRequest | dict[str, Any]],
        layer: LayerBucketSpec,
    ) -> list[BucketMappingResult]:
        """Map N requests (batch=N) with guaranteed per-unit parity to assign_single."""
        parsed = [
            item if isinstance(item, TrafficHashRequest) else TrafficHashRequest.from_dict(item)
            for item in requests
        ]
        return map_batch_requests(parsed, layer)

    def verify_batch_parity(
        self,
        requests: Sequence[TrafficHashRequest | dict[str, Any]],
        layer: LayerBucketSpec,
    ) -> dict[str, Any]:
        """Verify every item in batch=N produces the exact same slot and variant as batch=1."""
        parsed = [
            item if isinstance(item, TrafficHashRequest) else TrafficHashRequest.from_dict(item)
            for item in requests
        ]
        batch_results = map_batch_requests(parsed, layer)
        mismatches: list[str] = []
        for req, batch_item in zip(parsed, batch_results):
            single_item = map_single_request(req, layer)
            if (
                single_item.bucket_slot != batch_item.bucket_slot
                or single_item.variant_id != batch_item.variant_id
                or single_item.digest_prefix != batch_item.digest_prefix
            ):
                mismatches.append(req.request_id)
        return {
            "layer_id": layer.layer_id,
            "checked_count": len(parsed),
            "parity_ok": len(mismatches) == 0,
            "mismatched_request_ids": mismatches,
        }

    def measure_cross_layer_orthogonality(
        self,
        patient_tokens: Sequence[str],
        layer_a: LayerBucketSpec,
        layer_b: LayerBucketSpec,
    ) -> dict[str, Any]:
        """Measure joint variant pair distribution across two salted layers."""
        if layer_a.layer_salt == layer_b.layer_salt:
            raise TrafficHashError(
                f"Orthogonal layers '{layer_a.layer_id}' and '{layer_b.layer_id}' must not share layer_salt"
            )
        validate_layer_spec(layer_a)
        validate_layer_spec(layer_b)
        pair_counts: Counter[tuple[str, str]] = Counter()
        for idx, token in enumerate(patient_tokens):
            slot_a, _ = compute_salted_bucket_slot(token, layer_a.layer_id, layer_a.layer_salt, layer_a.total_bps)
            slot_b, _ = compute_salted_bucket_slot(token, layer_b.layer_id, layer_b.layer_salt, layer_b.total_bps)
            var_a = next(r.variant_id for r in layer_a.slot_ranges if r.contains(slot_a))
            var_b = next(r.variant_id for r in layer_b.slot_ranges if r.contains(slot_b))
            pair_counts[(var_a, var_b)] += 1
        return {
            "sample_size": len(patient_tokens),
            "distinct_joint_cells": len(pair_counts),
            "joint_distribution": {f"{a}|{b}": count for (a, b), count in sorted(pair_counts.items())},
        }
