"""Hamilton largest-remainder basis-point allocator with strict conservation checks."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_FLOOR
from typing import Sequence

from .contracts import (
    TOTAL_BASIS_POINTS,
    BucketBudgetAllocation,
    BudgetConservationError,
    VariantBudgetSlice,
    VariantWeightInput,
)


def _validate_weights(
    variants: Sequence[VariantWeightInput],
    total_bps: int,
) -> tuple[list[VariantWeightInput], Decimal]:
    if total_bps <= 0:
        raise BudgetConservationError(f"total_bps must be positive, got {total_bps}")
    if not variants:
        raise BudgetConservationError("At least one variant weight is required for slot allocation")
    seen: set[str] = set()
    cleaned: list[VariantWeightInput] = []
    total_weight = Decimal("0")
    for item in variants:
        vid = item.variant_id.strip()
        if not vid:
            raise BudgetConservationError("Empty variant_id cannot receive traffic budget")
        if vid in seen:
            raise BudgetConservationError(f"Duplicate variant_id '{vid}' in budget specification")
        if not math.isfinite(item.weight) or item.weight < 0.0:
            raise BudgetConservationError(f"Variant '{vid}' weight must be finite and non-negative")
        seen.add(vid)
        cleaned.append(VariantWeightInput(variant_id=vid, weight=item.weight))
        total_weight += Decimal(str(item.weight))
    if total_weight <= Decimal("0"):
        raise BudgetConservationError("Sum of variant weights must be strictly positive")
    return cleaned, total_weight


def assert_budget_conservation(allocation: BucketBudgetAllocation) -> None:
    """Assert exact 10,000-bps conservation, contiguous intervals, and zero overlap/gaps."""
    if allocation.total_bps <= 0:
        raise BudgetConservationError(f"Invalid total_bps={allocation.total_bps}")
    if not allocation.slices:
        raise BudgetConservationError("Allocation contains zero variant slices")
    sum_bps = sum(item.allocated_bps for item in allocation.slices)
    if sum_bps != allocation.total_bps:
        raise BudgetConservationError(
            f"Budget conservation violated for layer '{allocation.layer_id}': "
            f"allocated {sum_bps} != expected {allocation.total_bps}"
        )
    cursor = 0
    for item in allocation.slices:
        if item.allocated_bps < 0:
            raise BudgetConservationError(f"Negative bps {item.allocated_bps} on '{item.variant_id}'")
        if item.start_bps != cursor:
            raise BudgetConservationError(
                f"Non-contiguous slot boundary on '{item.variant_id}': "
                f"expected start {cursor}, got {item.start_bps}"
            )
        if item.end_bps - item.start_bps != item.allocated_bps:
            raise BudgetConservationError(
                f"Interval width mismatch on '{item.variant_id}': "
                f"[{item.start_bps}, {item.end_bps}) != {item.allocated_bps}"
            )
        cursor = item.end_bps
    if cursor != allocation.total_bps:
        raise BudgetConservationError(
            f"Terminal slot cursor {cursor} != total_bps {allocation.total_bps}"
        )


def allocate_largest_remainder_bps(
    layer_id: str,
    variants: Sequence[VariantWeightInput],
    baseline_variant: str,
    total_bps: int = TOTAL_BASIS_POINTS,
    is_baseline_rollback: bool = False,
) -> BucketBudgetAllocation:
    """Allocate exactly `total_bps` integer slots using Decimal Hamilton largest remainder."""
    cleaned, total_weight = _validate_weights(variants, total_bps)
    if not any(item.variant_id == baseline_variant for item in cleaned):
        raise BudgetConservationError(
            f"Baseline variant '{baseline_variant}' is missing from layer '{layer_id}' variants"
        )

    total_bps_dec = Decimal(total_bps)
    quotas: list[tuple[VariantWeightInput, int, Decimal, Decimal]] = []
    floor_sum = 0
    for item in cleaned:
        exact_ratio = Decimal(str(item.weight)) / total_weight
        exact_quota = exact_ratio * total_bps_dec
        floored = int(exact_quota.to_integral_value(rounding=ROUND_FLOOR))
        remainder = exact_quota - Decimal(floored)
        floor_sum += floored
        quotas.append((item, floored, remainder, exact_ratio))

    leftover_bps = total_bps - floor_sum
    if leftover_bps < 0 or leftover_bps > len(cleaned):
        raise BudgetConservationError(
            f"Unexpected remainder pool {leftover_bps} for {len(cleaned)} variants"
        )

    ranked_indices = sorted(
        range(len(quotas)),
        key=lambda idx: (-quotas[idx][2], -Decimal(str(quotas[idx][0].weight)), quotas[idx][0].variant_id),
    )
    bonus_by_idx = {idx: 0 for idx in range(len(quotas))}
    for idx in ranked_indices[:leftover_bps]:
        bonus_by_idx[idx] = 1

    slices: list[VariantBudgetSlice] = []
    cursor = 0
    for idx, (item, floored, _, exact_ratio) in enumerate(quotas):
        bonus = bonus_by_idx[idx]
        allocated = floored + bonus
        end_bps = cursor + allocated
        slices.append(
            VariantBudgetSlice(
                variant_id=item.variant_id,
                allocated_bps=allocated,
                start_bps=cursor,
                end_bps=end_bps,
                exact_ratio=float(round(exact_ratio, 8)),
                remainder_bonus=bonus,
            )
        )
        cursor = end_bps

    allocation = BucketBudgetAllocation(
        layer_id=layer_id,
        total_bps=total_bps,
        slices=tuple(slices),
        baseline_variant=baseline_variant,
        is_baseline_rollback=is_baseline_rollback,
    )
    assert_budget_conservation(allocation)
    return allocation
