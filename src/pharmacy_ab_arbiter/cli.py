"""CLI entrypoint and runtime wiring for pharmacy_ab_arbiter."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .bucket_budget_splitter import BucketBudgetService
from .core import OptimisticLockConflictError, RxWalDatabase, default_db_path, load_json_file
from .ortho_layer_router import OrthoLayerRouterService
from .refund_spike_breaker import BreakerPolicyConfig, RefundSpikeBreakerService
from .rx_ab_audit_trail import RxAbAuditTrailService
from .rx_exp_state_store import DeployConflictError, RxExpStateService
from .rx_traffic_hasher import RxTrafficHasherService
from .srm_chi_inspector import SrmChiInspectorService


def resolve_project_root() -> Path:
    """Locate project root containing configs/ and sample_data/."""
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "configs").is_dir():
        return candidate
    return Path.cwd()


@dataclass
class ArbiterRuntime:
    """Wired multi-module runtime binding M1..M7 to a shared SQLite WAL database."""

    db: RxWalDatabase
    budget_service: BucketBudgetService
    hasher_service: RxTrafficHasherService
    srm_service: SrmChiInspectorService
    state_service: RxExpStateService
    router_service: OrthoLayerRouterService
    breaker_service: RefundSpikeBreakerService
    audit_service: RxAbAuditTrailService


def build_arbiter_runtime(
    db_path: Path | str | None = None,
    config_dir: Path | str | None = None,
    catalog_path: Path | str | None = None,
    seed_if_empty: bool = True,
) -> ArbiterRuntime:
    """Construct all 7 services, wire config_hash subscribers, and seed catalog if empty."""
    root = resolve_project_root()
    cfg_dir = Path(config_dir) if config_dir else root / "configs"
    defaults = load_json_file(cfg_dir / "rx_ab_defaults.json")
    policies = load_json_file(cfg_dir / "rx_ab_policies.json")

    db = RxWalDatabase(db_path or default_db_path())
    budget_svc = BucketBudgetService(total_bps=int(defaults.get("total_basis_points", 10_000)))
    hasher_svc = RxTrafficHasherService()
    srm_cluster_defaults = defaults.get("srm_cluster_defaults", {})
    srm_svc = SrmChiInspectorService(
        default_alpha=float(defaults.get("default_srm_alpha", 0.001)),
        min_sample_size=int(defaults.get("min_srm_sample_size", 30)),
        min_cluster_count=int(srm_cluster_defaults.get("min_cluster_count", 8)),
        max_observe_windows=int(srm_cluster_defaults.get("max_observe_windows", 3)),
    )
    state_svc = RxExpStateService(db=db, budget_service=budget_svc)
    router_svc = OrthoLayerRouterService(
        hasher_service=hasher_svc,
        rules=policies.get("rules", []),
        state_service=state_svc,
    )
    breaker_svc = RefundSpikeBreakerService(
        db=db,
        srm_service=srm_svc,
        state_service=state_svc,
        default_policy=BreakerPolicyConfig.from_dict(defaults.get("guardrail_defaults", {})),
    )
    audit_svc = RxAbAuditTrailService(db=db, state_service=state_svc)

    if seed_if_empty and not state_svc.list_experiments():
        cat_file = Path(catalog_path) if catalog_path else root / "sample_data" / "rx_experiments_catalog.json"
        if cat_file.is_file():
            catalog = load_json_file(cat_file)
            for exp_spec in catalog.get("experiments", []):
                state_svc.deploy_experiment(
                    exp_spec,
                    expected_version=0,
                    operator="bootstrap_seed",
                    reason="initial_catalog_bootstrap",
                )

    return ArbiterRuntime(
        db=db,
        budget_service=budget_svc,
        hasher_service=hasher_svc,
        srm_service=srm_svc,
        state_service=state_svc,
        router_service=router_svc,
        breaker_service=breaker_svc,
        audit_service=audit_svc,
    )


def run_demo_workflow(db_path: Path | str | None = None, export_path: Path | str | None = None) -> dict[str, Any]:
    """Execute end-to-end orthogonal routing, SRM inspection, refund spike trip, and export."""
    root = resolve_project_root()
    events = load_json_file(root / "sample_data" / "pharmacy_traffic_events.json")
    with tempfile.TemporaryDirectory(prefix="rx_ab_demo_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        active_db = Path(db_path) if db_path else tmp_root / "demo_pharmacy_ab.db"
        snapshot_target = Path(export_path) if export_path else tmp_root / "demo_audit_snapshot.json"
        runtime = build_arbiter_runtime(db_path=active_db, seed_if_empty=True)

        initial_hash = runtime.state_service.get_global_config_hash()
        verdicts = []
        for req in events.get("traffic_requests", []):
            verdict = runtime.router_service.route_request(req)
            runtime.audit_service.record_routing_verdict(verdict)
            verdicts.append(verdict.to_dict())

        breaker_steps = []
        vouchers = []
        for win in events.get("telemetry_windows", []):
            decision = runtime.breaker_service.evaluate_window(win)
            exp_snap = runtime.state_service.get_experiment(decision.experiment_id)
            layer_id = exp_snap.layer_id if exp_snap else "UNKNOWN"
            _, voucher = runtime.audit_service.record_breaker_evaluation(decision, layer_id=layer_id)
            breaker_steps.append(decision.to_dict())
            if voucher is not None:
                vouchers.append(voucher.to_dict())

        post_trip_hash = runtime.state_service.get_global_config_hash()
        post_trip_verdict = runtime.router_service.route_request(events["traffic_requests"][0]).to_dict()
        exported_file = runtime.audit_service.export_audit_snapshot(snapshot_target)

        return {
            "mode": "demo",
            "initial_global_config_hash": initial_hash,
            "post_trip_global_config_hash": post_trip_hash,
            "hash_propagated_across_modules": (
                runtime.router_service.active_global_config_hash == post_trip_hash
                and runtime.breaker_service.active_global_config_hash == post_trip_hash
                and runtime.audit_service.active_global_config_hash == post_trip_hash
            ),
            "routed_requests_count": len(verdicts),
            "sample_verdict_pre_trip": verdicts[0] if verdicts else None,
            "sample_verdict_post_trip": post_trip_verdict,
            "breaker_evaluations": breaker_steps,
            "rollback_vouchers": vouchers,
            "audit_counts": runtime.audit_service.summary_counts(),
            "snapshot_exported": exported_file.is_file(),
        }


def run_degraded_workflow() -> dict[str, Any]:
    """Run dirty and edge-case diagnostic checks without raising unhandled exceptions."""
    root = resolve_project_root()
    dirty = load_json_file(root / "sample_data" / "dirty_rx_ab_cases.json")

    with tempfile.TemporaryDirectory(prefix="rx_ab_degraded_") as tmp_dir:
        runtime = build_arbiter_runtime(db_path=Path(tmp_dir) / "degraded.db", seed_if_empty=True)

        # 1. Empty 0/0 & partial 0/0 SRM safety
        exp_snap = runtime.state_service.get_experiment("exp_rx_recall_v3")
        assert exp_snap is not None
        expected_bps = {s["variant_id"]: s["allocated_bps"] for s in exp_snap.allocations["slices"]}
        empty_srm = runtime.srm_service.inspect_window(
            {
                "experiment_id": "exp_rx_recall_v3",
                "window_id": dirty["empty_bucket_window"]["window_id"],
                "expected_bps_by_variant": expected_bps,
                "observed_by_variant": dirty["empty_bucket_window"]["bucket_observations"],
            }
        )
        otc_snap = runtime.state_service.get_experiment("exp_otc_rerank_night")
        assert otc_snap is not None
        otc_bps = {s["variant_id"]: s["allocated_bps"] for s in otc_snap.allocations["slices"]}
        partial_srm = runtime.srm_service.inspect_window(
            {
                "experiment_id": "exp_otc_rerank_night",
                "window_id": dirty["partial_empty_bucket_window"]["window_id"],
                "expected_bps_by_variant": otc_bps,
                "observed_by_variant": dirty["partial_empty_bucket_window"]["bucket_observations"],
            }
        )

        # 2. Welford large-offset zero-variance safety
        welford_res = runtime.srm_service.summarize_baseline_series(
            dirty["large_offset_constant_series"],
            current_value=dirty["large_offset_constant_series"][0],
        )

        # 3. Extreme Softmax stability
        softmax_cases = {}
        for item in dirty["extreme_logits_cases"]:
            probs = runtime.breaker_service.calibrate_decision_probabilities(item["logits"])
            softmax_cases[item["name"]] = {"probs": list(probs), "sum": round(sum(probs), 12)}

        # 4. 10,000 bps Hamilton allocation conservation
        budget_alloc = runtime.budget_service.allocate_from_specs(
            layer_id="L_DEGRADED_TEST",
            raw_variants=dirty["non_integer_budget_weights"],
            baseline_variant="control_alpha",
        )

        # 5. Batch=1 vs Batch=N parity
        layer_spec = runtime.hasher_service.build_layer_spec(
            experiment_id=exp_snap.experiment_id,
            layer_id=exp_snap.layer_id,
            layer_salt=exp_snap.layer_salt,
            slices=exp_snap.allocations["slices"],
        )
        parity = runtime.hasher_service.verify_batch_parity(dirty["batch_parity_requests"], layer_spec)

        # 6. Rule permutation invariance
        forward_verdict = runtime.router_service.route_request(dirty["batch_parity_requests"][1])
        reversed_rules = list(reversed(runtime.router_service.get_rules()))
        runtime.router_service.set_rules(reversed_rules)
        reversed_verdict = runtime.router_service.route_request(dirty["batch_parity_requests"][1])

        # 7. WAL optimistic lock rejection
        optimistic_conflict_caught = False
        try:
            runtime.state_service.trip_to_baseline(
                experiment_id="exp_rx_recall_v3",
                expected_version=999,
                operator="degraded_probe",
                reason="stale_version_test",
            )
        except OptimisticLockConflictError:
            optimistic_conflict_caught = True

        # 8. Deploy conflict rejection: salt collision across layers + occupied layer
        salt_conflict_caught = False
        try:
            runtime.state_service.deploy_experiment(
                {
                    "experiment_id": "exp_degraded_salt_clone",
                    "layer_id": "L_DEGRADED_OTHER",
                    "layer_salt": "salt_rx_recall_2026_q4_a9f",
                    "baseline_variant": "control_x",
                    "variants": [{"variant_id": "control_x", "weight": 1.0}],
                },
                expected_version=0,
                operator="degraded_probe",
                reason="salt_collision_probe",
            )
        except DeployConflictError as exc:
            salt_conflict_caught = exc.conflict_kind == "SALT_COLLISION"

        layer_conflict_caught = False
        try:
            runtime.state_service.deploy_experiment(
                {
                    "experiment_id": "exp_degraded_layer_squatter",
                    "layer_id": "L_RX_RECALL",
                    "layer_salt": "salt_degraded_unique_9zq",
                    "baseline_variant": "control_y",
                    "variants": [{"variant_id": "control_y", "weight": 1.0}],
                },
                expected_version=0,
                operator="degraded_probe",
                reason="layer_occupied_probe",
            )
        except DeployConflictError as exc:
            layer_conflict_caught = exc.conflict_kind == "LAYER_OCCUPIED"

        recall_head = runtime.state_service.get_experiment("exp_rx_recall_v3")
        old_version_retained = (
            recall_head is not None
            and recall_head.version_num == 1
            and recall_head.state == "ACTIVE"
            and runtime.state_service.get_experiment("exp_degraded_salt_clone") is None
            and runtime.state_service.get_experiment("exp_degraded_layer_squatter") is None
        )

        return {
            "mode": "degraded",
            "empty_bucket_srm_status": empty_srm.srm_status,
            "partial_empty_buckets": list(partial_srm.empty_buckets),
            "welford_large_offset": welford_res.to_dict(),
            "extreme_softmax": softmax_cases,
            "budget_total_bps": sum(s.allocated_bps for s in budget_alloc.slices),
            "batch_parity_ok": parity["parity_ok"],
            "rule_permutation_invariant": forward_verdict.to_dict() == reversed_verdict.to_dict(),
            "optimistic_lock_conflict_caught": optimistic_conflict_caught,
            "salt_conflict_rejected": salt_conflict_caught,
            "layer_occupied_rejected": layer_conflict_caught,
            "old_version_retained_after_conflicts": old_version_retained,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pharmacy_ab_arbiter.cli",
        description="Pharmacy O2O orthogonal AB traffic splitter and refund-spike circuit breaker CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo_p = sub.add_parser("demo", help="Run full normal + refund-spike trip demonstration")
    demo_p.add_argument("--db-path", help="Optional SQLite WAL output path")
    demo_p.add_argument("--export-path", help="Optional atomic audit snapshot JSON path")

    sub.add_parser("degraded", help="Run dirty/degraded edge-case diagnostic suite")

    assign_p = sub.add_parser("assign-traffic", help="Assign orthogonal AB variants for traffic requests")
    assign_p.add_argument("--db-path", help="SQLite WAL database path")
    assign_p.add_argument("--input-file", help="JSON file containing request or list of requests")
    assign_p.add_argument("--request-id", default="req-cli-001")
    assign_p.add_argument("--user-key", default="pat_cli_1001")
    assign_p.add_argument("--pharmacy-id", default="phm_cli_01")
    assign_p.add_argument("--category", default="respiratory_otc")
    assign_p.add_argument("--prescription", action="store_true")
    assign_p.add_argument("--cold-chain", action="store_true")
    assign_p.add_argument("--no-thermal-pack", action="store_true")
    assign_p.add_argument("--night-order", action="store_true")
    assign_p.add_argument("--insurance", action="store_true")
    assign_p.add_argument("--city-tier", default="tier1")

    guard_p = sub.add_parser("check-guardrail", help="Evaluate SRM + refund spike guardrail window")
    guard_p.add_argument("--db-path", help="SQLite WAL database path")
    guard_p.add_argument("--input-file", required=True, help="JSON telemetry window payload")
    guard_p.add_argument("--export-path", help="Optional atomic audit snapshot export path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        result = run_demo_workflow(db_path=args.db_path, export_path=args.export_path)
    elif args.command == "degraded":
        result = run_degraded_workflow()
    elif args.command == "assign-traffic":
        runtime = build_arbiter_runtime(db_path=args.db_path, seed_if_empty=True)
        if args.input_file:
            raw = load_json_file(args.input_file)
            requests = raw if isinstance(raw, list) else raw.get("traffic_requests", [raw])
        else:
            requests = [
                {
                    "request_id": args.request_id,
                    "patient_token": args.user_key,
                    "pharmacy_id": args.pharmacy_id,
                    "drug_category": args.category,
                    "is_prescription": args.prescription,
                    "requires_cold_chain": args.cold_chain,
                    "pharmacy_has_thermal_pack": not args.no_thermal_pack,
                    "is_night_order": args.night_order,
                    "medical_insurance_pay": args.insurance,
                    "city_tier": args.city_tier,
                }
            ]
        verdicts = []
        for req in requests:
            verdict = runtime.router_service.route_request(req)
            runtime.audit_service.record_routing_verdict(verdict)
            verdicts.append(verdict.to_dict())
        result = {
            "global_config_hash": runtime.state_service.get_global_config_hash(),
            "verdicts": verdicts,
        }
    elif args.command == "check-guardrail":
        runtime = build_arbiter_runtime(db_path=args.db_path, seed_if_empty=True)
        payload = load_json_file(args.input_file)
        decision = runtime.breaker_service.evaluate_window(payload)
        exp_snap = runtime.state_service.get_experiment(decision.experiment_id)
        _, voucher = runtime.audit_service.record_breaker_evaluation(
            decision,
            layer_id=exp_snap.layer_id if exp_snap else "UNKNOWN",
        )
        exported = None
        if args.export_path:
            exported = str(runtime.audit_service.export_audit_snapshot(args.export_path))
        result = {
            "decision": decision.to_dict(),
            "rollback_voucher": voucher.to_dict() if voucher else None,
            "exported_snapshot": exported,
        }
    else:
        parser.error(f"Unsupported command {args.command}")
        return 2

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
