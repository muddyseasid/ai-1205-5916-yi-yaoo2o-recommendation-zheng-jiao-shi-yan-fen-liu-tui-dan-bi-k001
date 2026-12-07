"""Service facade for basis-point traffic budget splitting and baseline rollback cuts."""

from __future__ import annotations

from typing import Any, Sequence

from .budget_allocator import allocate_largest_remainder_bps, assert_budget_conservation
from .contracts import (
    TOTAL_BASIS_POINTS,
    BucketBudgetAllocation,
    BudgetConservationError,
    VariantWeightInput,
)


class BucketBudgetService:
    """Stateless service allocating and verifying 10,000-bps experiment budgets."""

    def __init__(self, total_bps: int = TOTAL_BASIS_POINTS) -> None:
        if total_bps <= 0:
            raise BudgetConservationError(f"total_bps must be positive, got {total_bps}")
        self.total_bps = total_bps

    def allocate_from_specs(
        self,
        layer_id: str,
        raw_variants: Sequence[dict[str, Any] | VariantWeightInput],
        baseline_variant: str,
    ) -> BucketBudgetAllocation:
        """Build a conservative basis-point partition from variant weight dicts or contracts."""
        parsed = [
            item if isinstance(item, VariantWeightInput) else VariantWeightInput.from_dict(item)
            for item in raw_variants
        ]
        return allocate_largest_remainder_bps(
            layer_id=layer_id,
            variants=parsed,
            baseline_variant=baseline_variant,
            total_bps=self.total_bps,
            is_baseline_rollback=False,
        )

    def build_baseline_cutover(
        self,
        current_allocation: BucketBudgetAllocation,
    ) -> BucketBudgetAllocation:
        """Redirect 100% of layer traffic slots to the baseline control variant."""
        weights = [
            VariantWeightInput(
                variant_id=sl.variant_id,
                weight=1.0 if sl.variant_id == current_allocation.baseline_variant else 0.0,
            )
            for sl in current_allocation.slices
        ]
        return allocate_largest_remainder_bps(
            layer_id=current_allocation.layer_id,
            variants=weights,
            baseline_variant=current_allocation.baseline_variant,
            total_bps=current_allocation.total_bps,
            is_baseline_rollback=True,
        )

    def verify_allocation(self, allocation: BucketBudgetAllocation) -> BucketBudgetAllocation:
        """Verify an externally deserialized allocation against conservation invariants."""
        assert_budget_conservation(allocation)
        if allocation.total_bps != self.total_bps:
            raise BudgetConservationError(
                f"Expected total_bps={self.total_bps}, got {allocation.total_bps}"
            )
        return allocation

    def rebalance_with_holdout(
        self,
        layer_id: str,
        raw_variants: Sequence[dict[str, Any] | VariantWeightInput],
        baseline_variant: str,
        min_baseline_ratio: float = 0.10,
    ) -> BucketBudgetAllocation:
        """Ensure the baseline variant retains at least `min_baseline_ratio` of total traffic."""
        if not (0.0 <= min_baseline_ratio <= 1.0):
            raise BudgetConservationError("min_baseline_ratio must lie in [0.0, 1.0]")
        parsed = [
            item if isinstance(item, VariantWeightInput) else VariantWeightInput.from_dict(item)
            for item in raw_variants
        ]
        total_w = sum(item.weight for item in parsed)
        if total_w <= 0:
            raise BudgetConservationError("Total weight must be positive")
        adjusted: list[VariantWeightInput] = []
        base_item = next((item for item in parsed if item.variant_id == baseline_variant), None)
        if base_item is None:
            raise BudgetConservationError(f"Missing baseline variant '{baseline_variant}'")
        if (base_item.weight / total_w) >= min_baseline_ratio:
            adjusted = parsed
        else:
            other_total = total_w - base_item.weight
            if other_total <= 0:
                adjusted = [
                    VariantWeightInput(
                        variant_id=item.variant_id,
                        weight=1.0 if item.variant_id == baseline_variant else 0.0,
                    )
                    for item in parsed
                ]
            else:
                remaining_share = 1.0 - min_baseline_ratio
                for item in parsed:
                    if item.variant_id == baseline_variant:
                        adjusted.append(VariantWeightInput(item.variant_id, min_baseline_ratio))
                    else:
                        adjusted.append(
                            VariantWeightInput(item.variant_id, remaining_share * (item.weight / other_total))
                        )
        return allocate_largest_remainder_bps(
            layer_id=layer_id,
            variants=adjusted,
            baseline_variant=baseline_variant,
            total_bps=self.total_bps,
        )
