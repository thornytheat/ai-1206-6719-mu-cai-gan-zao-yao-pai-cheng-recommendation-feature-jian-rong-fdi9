"""Standard-library ThreadingHTTPServer exposing timber kiln feature APIs."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlparse

from timber_kiln_feats.cli import TimberKilnEngine
from timber_kiln_feats.core import InvalidKilnInputError, KilnDomainError

ROUTES_CATALOG = [
    {"method": "GET", "path": "/healthz", "description": "Service health and active contract hash"},
    {"method": "GET", "path": "/routes", "description": "Available HTTP routes and runtime configuration"},
    {"method": "POST", "path": "/api/timber/features", "description": "Assemble leakage-guarded, fallback-resolved feature frames"},
    {"method": "POST", "path": "/api/timber/schema/upgrade", "description": "Optimistic-locked schema upgrade and cache invalidation"},
    {"method": "POST", "path": "/api/timber/schema/rollback", "description": "Optimistic-locked schema rollback and cache invalidation"},
    {"method": "GET", "path": "/api/timber/logs", "description": "Query config-hash-bound feature audit archive"},
    {"method": "POST", "path": "/api/timber/probe-recall", "description": "Withdraw a published probe reading and classify schedule impacts"},
    {"method": "POST", "path": "/api/timber/assembly/replay", "description": "Replay an assembly batch with current withdrawals applied"},
    {"method": "POST", "path": "/api/timber/suspended/resolve", "description": "Recompute all currently suspended zone results"},
    {"method": "GET", "path": "/api/timber/suspended", "description": "List zone results currently suspended by recalls"},
]


class TimberKilnHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying a shared TimberKilnEngine instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], engine: TimberKilnEngine) -> None:
        self.engine = engine
        super().__init__(server_address, TimberKilnRequestHandler)


class TimberKilnRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler for timber kiln feature compatibility endpoints."""

    server: TimberKilnHttpServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise InvalidKilnInputError("Invalid Content-Length header", error_code="E_BAD_CONTENT_LENGTH") from exc
        if length <= 0:
            raise InvalidKilnInputError("Empty JSON request body", error_code="E_EMPTY_BODY")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidKilnInputError(f"Malformed JSON body: {exc}", error_code="E_MALFORMED_JSON") from exc
        if not isinstance(parsed, dict):
            raise InvalidKilnInputError("JSON payload must be an object", error_code="E_INVALID_JSON_ROOT")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/healthz":
                active = self.server.engine.vault.get_active_contract()
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "timber_kiln_feats",
                        "contract_version": active.version,
                        "schema_version": active.schema_version,
                        "config_hash": active.config_hash,
                    },
                )
                return
            if path == "/routes":
                self._send_json(
                    200,
                    {
                        "service": "timber_kiln_feats",
                        "routes": ROUTES_CATALOG,
                    },
                )
                return
            if path == "/api/timber/logs":
                qs = parse_qs(parsed.query)
                limit_str = qs.get("limit", ["25"])[0]
                filter_flag = qs.get("filter_config", ["0"])[0] in {"1", "true", "True"}
                try:
                    limit = max(1, min(500, int(limit_str)))
                except ValueError as exc:
                    raise InvalidKilnInputError("limit must be an integer", error_code="E_INVALID_LIMIT") from exc
                active = self.server.engine.vault.get_active_contract()
                summary = self.server.engine.feat_log.query_logs(
                    active.config_hash,
                    limit=limit,
                    filter_by_config_hash=filter_flag,
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "active_config_hash": summary.active_config_hash,
                        "total_returned": summary.total_returned,
                        "cache_hit": summary.cache_hit,
                        "total_leakage_blocked": summary.total_leakage_blocked,
                        "total_ood_rejected": summary.total_ood_rejected,
                        "fallback_totals": summary.fallback_totals,
                        "records": list(summary.records),
                    },
                )
                return
            if path == "/api/timber/suspended":
                suspended = self.server.engine.recall.list_suspended_results()
                self._send_json(200, {"ok": True, "count": len(suspended), "results": suspended})
                return
            self._send_json(404, {"ok": False, "error_code": "E_ROUTE_NOT_FOUND", "message": f"Unknown route: {path}"})
        except KilnDomainError as exc:
            self._send_json(exc.http_status, {"ok": False, **exc.to_dict()})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            payload = self._read_json_body()
            if path == "/api/timber/features":
                result = self.server.engine.assemble_features(payload)
                self._send_json(200, result)
                return
            if path == "/api/timber/schema/upgrade":
                expected = payload.get("expected_version")
                target = payload.get("target_schema_version")
                if expected is None or target is None:
                    raise InvalidKilnInputError(
                        "Both expected_version and target_schema_version are required",
                        error_code="E_MISSING_CONTRACT_PARAMS",
                    )
                outcome = self.server.engine.vault.upgrade(
                    expected_version=int(expected),
                    target_schema_version=int(target),
                    operator=str(payload.get("operator", "http_operator")),
                    reason=str(payload.get("reason", "http upgrade")),
                    extra_overrides=payload.get("extra_overrides"),
                )
                self._send_json(200, {"ok": True, "mutation": asdict(outcome)})
                return
            if path == "/api/timber/schema/rollback":
                expected = payload.get("expected_version")
                target = payload.get("target_schema_version")
                if expected is None or target is None:
                    raise InvalidKilnInputError(
                        "Both expected_version and target_schema_version are required",
                        error_code="E_MISSING_CONTRACT_PARAMS",
                    )
                outcome = self.server.engine.vault.rollback(
                    expected_version=int(expected),
                    target_schema_version=int(target),
                    operator=str(payload.get("operator", "http_operator")),
                    reason=str(payload.get("reason", "http rollback")),
                    extra_overrides=payload.get("extra_overrides"),
                )
                self._send_json(200, {"ok": True, "mutation": asdict(outcome)})
                return
            if path == "/api/timber/probe-recall":
                required = ("kiln_id", "zone_id", "probe_id", "ts", "idempotency_key")
                missing = [k for k in required if not payload.get(k)]
                if missing:
                    raise InvalidKilnInputError(
                        f"probe-recall requires: {', '.join(required)}",
                        error_code="E_MISSING_RECALL_PARAMS",
                        detail={"missing": missing},
                    )
                outcome = self.server.engine.recall_probe_reading(
                    kiln_id=str(payload["kiln_id"]),
                    zone_id=str(payload["zone_id"]),
                    probe_id=str(payload["probe_id"]),
                    ts_iso=str(payload["ts"]),
                    reason=str(payload.get("reason", "http probe recall")),
                    operator=str(payload.get("operator", "http_operator")),
                    idempotency_key=str(payload["idempotency_key"]),
                    expected_fingerprint=payload.get("expected_fingerprint"),
                )
                self._send_json(200, {"ok": True, "recall": asdict(outcome)})
                return
            if path == "/api/timber/assembly/replay":
                batch_id = payload.get("batch_id")
                if batch_id is None:
                    raise InvalidKilnInputError("batch_id is required", error_code="E_MISSING_RECALL_PARAMS")
                self._send_json(200, self.server.engine.replay_assembly_batch(int(batch_id)))
                return
            if path == "/api/timber/suspended/resolve":
                resolution = self.server.engine.resolve_suspended_results()
                self._send_json(200, {"ok": True, "resolution": asdict(resolution)})
                return
            self._send_json(404, {"ok": False, "error_code": "E_ROUTE_NOT_FOUND", "message": f"Unknown route: {path}"})
        except KilnDomainError as exc:
            self._send_json(exc.http_status, {"ok": False, **exc.to_dict()})
        except (TypeError, ValueError) as exc:
            self._send_json(400, {"ok": False, "error_code": "E_BAD_REQUEST_VALUES", "message": str(exc)})


def create_server(host: str | None = None, port: int | None = None, db_path: str | None = None) -> TimberKilnHttpServer:
    resolved_host = host or os.environ.get("TKF_HOST", "0.0.0.0")
    resolved_port = int(port if port is not None else os.environ.get("TKF_PORT", "8000"))
    engine = TimberKilnEngine(db_path=db_path)
    return TimberKilnHttpServer((resolved_host, resolved_port), engine)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Timber kiln feature HTTP API server")
    parser.add_argument("--host", default=os.environ.get("TKF_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TKF_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("TKF_DB_PATH"))
    args = parser.parse_args(argv)
    srv = create_server(host=args.host, port=args.port, db_path=args.db_path)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
