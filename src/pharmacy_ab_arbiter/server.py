"""Pure stdlib ThreadingHTTPServer API for pharmacy_ab_arbiter."""

from __future__ import annotations

import argparse
import json
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .bucket_budget_splitter import BudgetConservationError
from .cli import ArbiterRuntime, build_arbiter_runtime
from .core import OptimisticLockConflictError
from .ortho_layer_router import RouterConfigError
from .refund_spike_breaker import BreakerStateError
from .rx_exp_state_store import DeployConflictError, ExperimentStateError
from .rx_traffic_hasher import TrafficHashError

ROUTE_CATALOG = [
    {"method": "GET", "path": "/healthz", "summary": "SQLite WAL health and active config_hash probe"},
    {"method": "GET", "path": "/routes", "summary": "List API routes and active orthogonal experiments"},
    {"method": "POST", "path": "/api/v1/rxab/assign", "summary": "Assign orthogonal variants for request(s)"},
    {"method": "POST", "path": "/api/v1/rxab/guardrail/evaluate", "summary": "Evaluate SRM and refund spike breaker"},
    {"method": "POST", "path": "/api/v1/rxab/experiment/deploy", "summary": "Deploy experiment epoch with optimistic lock"},
    {"method": "GET", "path": "/api/v1/rxab/audit/recent", "summary": "Fetch recent audit verdicts and rollback vouchers"},
]


class RxAbHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding shared ArbiterRuntime and request lock."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], runtime: ArbiterRuntime) -> None:
        self.runtime = runtime
        self.api_lock = threading.Lock()
        super().__init__(server_address, RxAbRequestHandler)


class RxAbRequestHandler(BaseHTTPRequestHandler):
    """HTTP JSON request dispatcher for orthogonal AB arbitration and circuit breaking."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length_hdr = self.headers.get("Content-Length", "0")
        try:
            length = int(length_hdr)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length <= 0 or length > 2 * 1024 * 1024:
            raise ValueError("Request body must be non-empty JSON under 2MB")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON request payload must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        rt: RxAbHttpServer = self.server  # type: ignore[assignment]

        if path == "/healthz":
            probe = rt.runtime.db.health_probe()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "wal": probe,
                    "global_config_hash": rt.runtime.state_service.get_global_config_hash(),
                },
            )
            return

        if path == "/routes":
            experiments = [item.to_dict() for item in rt.runtime.state_service.list_experiments()]
            self._send_json(
                HTTPStatus.OK,
                {
                    "service": "pharmacy-ab-arbiter",
                    "routes": ROUTE_CATALOG,
                    "global_config_hash": rt.runtime.state_service.get_global_config_hash(),
                    "experiments": experiments,
                },
            )
            return

        if path == "/api/v1/rxab/audit/recent":
            limit = int(query.get("limit", ["50"])[0])
            kind = query.get("kind", [None])[0]
            exp_id = query.get("experiment_id", [None])[0]
            records = rt.runtime.audit_service.list_recent(limit=limit, record_kind=kind, experiment_id=exp_id)
            self._send_json(
                HTTPStatus.OK,
                {
                    "global_config_hash": rt.runtime.audit_service.active_global_config_hash,
                    "counts_by_kind": rt.runtime.audit_service.summary_counts(),
                    "records": records,
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown GET route '{path}'"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        rt: RxAbHttpServer = self.server  # type: ignore[assignment]

        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        try:
            with rt.api_lock:
                if path == "/api/v1/rxab/assign":
                    self._handle_assign(rt.runtime, body)
                    return
                if path == "/api/v1/rxab/guardrail/evaluate":
                    self._handle_guardrail_evaluate(rt.runtime, body)
                    return
                if path == "/api/v1/rxab/experiment/deploy":
                    self._handle_experiment_deploy(rt.runtime, body)
                    return
        except OptimisticLockConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return
        except DeployConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "conflict_kind": exc.conflict_kind,
                    "conflicting_experiment_id": exc.conflicting_experiment_id,
                },
            )
            return
        except (
            BudgetConservationError,
            TrafficHashError,
            RouterConfigError,
            BreakerStateError,
            ExperimentStateError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown POST route '{path}'"})

    def _handle_assign(self, runtime: ArbiterRuntime, body: dict[str, Any]) -> None:
        expected_hash = body.get("expected_global_config_hash")
        requests = body.get("requests")
        if requests is None:
            requests = [body]
        verdicts = []
        for req in requests:
            verdict = runtime.router_service.route_request(req, expected_global_config_hash=expected_hash)
            runtime.audit_service.record_routing_verdict(verdict)
            verdicts.append(verdict.to_dict())
        self._send_json(
            HTTPStatus.OK,
            {
                "global_config_hash": runtime.router_service.active_global_config_hash,
                "verdicts": verdicts,
            },
        )

    def _handle_guardrail_evaluate(self, runtime: ArbiterRuntime, body: dict[str, Any]) -> None:
        decision = runtime.breaker_service.evaluate_window(body)
        exp_snap = runtime.state_service.get_experiment(decision.experiment_id)
        _, voucher = runtime.audit_service.record_breaker_evaluation(
            decision,
            layer_id=exp_snap.layer_id if exp_snap else "UNKNOWN",
        )
        self._send_json(
            HTTPStatus.OK,
            {
                "decision": decision.to_dict(),
                "rollback_voucher": voucher.to_dict() if voucher else None,
                "global_config_hash": runtime.state_service.get_global_config_hash(),
            },
        )

    def _handle_experiment_deploy(self, runtime: ArbiterRuntime, body: dict[str, Any]) -> None:
        expected_version = int(body.get("expected_version", 0))
        operator = str(body.get("operator", "api_deployer"))
        reason = str(body.get("reason", "api_deploy_epoch"))
        broadcast = runtime.state_service.deploy_experiment(
            spec=body,
            expected_version=expected_version,
            operator=operator,
            reason=reason,
        )
        self._send_json(
            HTTPStatus.OK,
            {
                "broadcast": broadcast.to_dict(),
                "router_global_hash": runtime.router_service.active_global_config_hash,
                "breaker_global_hash": runtime.breaker_service.active_global_config_hash,
                "audit_global_hash": runtime.audit_service.active_global_config_hash,
            },
        )


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: Path | str | None = None,
    config_dir: Path | str | None = None,
) -> RxAbHttpServer:
    """Instantiate ThreadingHTTPServer bound to a live ArbiterRuntime."""
    runtime = build_arbiter_runtime(db_path=db_path, config_dir=config_dir, seed_if_empty=True)
    return RxAbHttpServer((host, port), runtime)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run pharmacy_ab_arbiter HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args(argv)

    server = create_http_server(host=args.host, port=args.port, db_path=args.db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
