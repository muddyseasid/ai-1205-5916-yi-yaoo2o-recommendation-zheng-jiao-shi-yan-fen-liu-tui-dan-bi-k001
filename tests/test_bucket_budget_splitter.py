"""Unit tests for M5 bucket_budget_splitter ( 10,000-bps conservation)."""

from __future__ import annotations

import unittest

from pharmacy_ab_arbiter.bucket_budget_splitter import (
    TOTAL_BASIS_POINTS,
    BucketBudgetAllocation,
    BucketBudgetService,
    BudgetConservationError,
    VariantBudgetSlice,
)


class TestBucketBudgetSplitter(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = BucketBudgetService(total_bps=TOTAL_BASIS_POINTS)

    def test_non_divisible_weights_strict_ten_thousand_bps_conservation(self) -> None:
        """Largest-remainder Hamilton allocation must sum to exactly 10,000 bps with zero gaps."""
        alloc = self.svc.allocate_from_specs(
            layer_id="L_RX_RECALL",
            raw_variants=[
                {"variant_id": "control_a", "weight": 1.0},
                {"variant_id": "treat_b", "weight": 1.0},
                {"variant_id": "treat_c", "weight": 1.0},
            ],
            baseline_variant="control_a",
        )
        total = sum(sl.allocated_bps for sl in alloc.slices)
        self.assertEqual(total, 10_000)
        self.assertEqual([sl.allocated_bps for sl in alloc.slices], [3334, 3333, 3333])
        self.assertEqual(alloc.slices[0].start_bps, 0)
        self.assertEqual(alloc.slices[-1].end_bps, 10_000)
        for slot in range(10_000):
            self.assertIn(alloc.variant_for_slot(slot), {"control_a", "treat_b", "treat_c"})

    def test_corrupted_slice_conservation_assertion_fails(self) -> None:
        """Verification must reject any partition whose total != 10,000 or has slot gaps."""
        bad_alloc = BucketBudgetAllocation(
            layer_id="L_BROKEN",
            total_bps=10_000,
            slices=(
                VariantBudgetSlice("control", 5000, 0, 5000, 0.5, 0),
                VariantBudgetSlice("treat", 4998, 5000, 9998, 0.4998, 0),
            ),
            baseline_variant="control",
        )
        with self.assertRaises(BudgetConservationError):
            self.svc.verify_allocation(bad_alloc)

    def test_baseline_cutover_redirects_all_ten_thousand_bps(self) -> None:
        alloc = self.svc.allocate_from_specs(
            layer_id="L_OTC_RERANK",
            raw_variants=[
                {"variant_id": "control_margin_dist", "weight": 0.50},
                {"variant_id": "treat_stockout_aware", "weight": 0.25},
                {"variant_id": "treat_night_courier_boost", "weight": 0.25},
            ],
            baseline_variant="control_margin_dist",
        )
        cutover = self.svc.build_baseline_cutover(alloc)
        self.assertTrue(cutover.is_baseline_rollback)
        self.assertEqual(cutover.slice_for_variant("control_margin_dist").allocated_bps, 10_000)  # type: ignore[union-attr]
        self.assertEqual(cutover.slice_for_variant("treat_stockout_aware").allocated_bps, 0)  # type: ignore[union-attr]
        self.assertEqual(sum(s.allocated_bps for s in cutover.slices), 10_000)

    def test_rebalance_enforces_minimum_baseline_holdout(self) -> None:
        alloc = self.svc.rebalance_with_holdout(
            layer_id="L_COLD_CHAIN_BADGE",
            raw_variants=[
                {"variant_id": "control_standard_eta", "weight": 0.02},
                {"variant_id": "treat_insulated_pack_tag", "weight": 0.98},
            ],
            baseline_variant="control_standard_eta",
            min_baseline_ratio=0.15,
        )
        base_slice = alloc.slice_for_variant("control_standard_eta")
        assert base_slice is not None
        self.assertEqual(base_slice.allocated_bps, 1500)
        self.assertEqual(sum(s.allocated_bps for s in alloc.slices), 10_000)

    def test_missing_baseline_variant_rejected(self) -> None:
        with self.assertRaises(BudgetConservationError):
            self.svc.allocate_from_specs(
                layer_id="L_INVALID",
                raw_variants=[{"variant_id": "treat_only", "weight": 1.0}],
                baseline_variant="control_missing",
            )

    def test_negative_or_zero_sum_weights_rejected(self) -> None:
        with self.assertRaises(BudgetConservationError):
            self.svc.allocate_from_specs(
                layer_id="L_ZERO",
                raw_variants=[
                    {"variant_id": "control", "weight": 0.0},
                    {"variant_id": "treat", "weight": 0.0},
                ],
                baseline_variant="control",
            )
        with self.assertRaises(BudgetConservationError):
            self.svc.allocate_from_specs(
                layer_id="L_NEG",
                raw_variants=[
                    {"variant_id": "control", "weight": 0.7},
                    {"variant_id": "treat", "weight": -0.3},
                ],
                baseline_variant="control",
            )


if __name__ == "__main__":
    unittest.main()
