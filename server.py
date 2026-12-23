#!/usr/bin/env python3
"""Local-first OTLP trace receiver and trace-mini web UI."""
from __future__ import annotations

import base64
import gzip
import io
import json
import os
import sqlite3
import threading
import time
import zlib
from concurrent import futures
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import grpc
from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("TRACE_DB_PATH", str(ROOT / "data" / "trace-mini.sqlite3")))
APP_HOST = os.environ.get("APP_HOST", "127.0.0.1")
APP_PORT = int(os.environ.get("APP_PORT", "8080"))
OTLP_HOST = os.environ.get("OTLP_HOST", "127.0.0.1")
OTLP_HTTP_PORT = int(os.environ.get("OTLP_HTTP_PORT", "4318"))
OTLP_GRPC_PORT = int(os.environ.get("OTLP_GRPC_PORT", "4317"))
SLOW_TRACE_MS = float(os.environ.get("SLOW_TRACE_MS", "500"))
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))
MAX_BODY_BYTES = 20 * 1024 * 1024


def connect_db(path: str | Path = DB_PATH) -> sqlite3.Connection:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(path: str | Path = DB_PATH) -> None:
    with connect_db(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS spans (
                span_id TEXT PRIMARY KEY,
                trace_id TEXT NOT NULL,
                parent_span_id TEXT,
                name TEXT NOT NULL,
                kind INTEGER NOT NULL DEFAULT 0,
                start_ns INTEGER NOT NULL,
                end_ns INTEGER NOT NULL,
                duration_ms REAL NOT NULL,
                status_code INTEGER NOT NULL DEFAULT 0,
                status_message TEXT NOT NULL DEFAULT '',
                service_name TEXT NOT NULL,
                resource_json TEXT NOT NULL,
                scope_name TEXT NOT NULL DEFAULT '',
                attributes_json TEXT NOT NULL,
                events_json TEXT NOT NULL,
                links_json TEXT NOT NULL,
                received_ns INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_spans_trace_id ON spans(trace_id, start_ns);
            CREATE INDEX IF NOT EXISTS idx_spans_service_start ON spans(service_name, start_ns);
            CREATE INDEX IF NOT EXISTS idx_spans_parent ON spans(trace_id, parent_span_id);
            CREATE TABLE IF NOT EXISTS traces (
                trace_id TEXT PRIMARY KEY,
                started_ns INTEGER NOT NULL,
                ended_ns INTEGER NOT NULL,
                root_span_id TEXT NOT NULL,
                root_span_name TEXT NOT NULL,
                root_service TEXT NOT NULL,
                duration_ms REAL NOT NULL,
                status TEXT NOT NULL,
                span_count INTEGER NOT NULL,
                updated_ns INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_traces_started ON traces(started_ns DESC);
            CREATE INDEX IF NOT EXISTS idx_traces_service_status ON traces(root_service, status, started_ns DESC);
        """)


def prune_old_data(path: str | Path = DB_PATH, retention_days: int = RETENTION_DAYS, now_ns: int | None = None) -> tuple[int, int]:
    if retention_days <= 0:
        return 0, 0
    cutoff = (now_ns or time.time_ns()) - retention_days * 24 * 60 * 60 * 1_000_000_000
    with connect_db(path) as conn:
        span_count = conn.execute("DELETE FROM spans WHERE trace_id IN (SELECT trace_id FROM traces WHERE started_ns<?)", (cutoff,)).rowcount
        trace_count = conn.execute("DELETE FROM traces WHERE started_ns<?", (cutoff,)).rowcount
    return span_count, trace_count


def _value(value: Any) -> Any:
    kind = value.WhichOneof("value")
    if kind is None:
        return None
    item = getattr(value, kind)
    if kind == "kvlist_value":
        return {entry.key: _value(entry.value) for entry in item.values}
    if kind == "array_value":
        return [_value(entry) for entry in item.values]
    if kind == "bytes_value":
        return {"base64": base64.b64encode(item).decode("ascii")}
    return item


def _attributes(items: Any) -> dict[str, Any]:
    return {entry.key: _value(entry.value) for entry in items}


def _span_rows(request: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    now_ns = time.time_ns()
    for resource_group in request.resource_spans:
        resource = _attributes(resource_group.resource.attributes) if resource_group.HasField("resource") else {}
        service = str(resource.get("service.name") or "unknown_service")
        for scope_group in resource_group.scope_spans:
            scope_name = scope_group.scope.name if scope_group.HasField("scope") else ""
            for span in scope_group.spans:
                trace_id = bytes(span.trace_id).hex()
                span_id = bytes(span.span_id).hex()
                parent = bytes(span.parent_span_id).hex() if span.parent_span_id else None
                if len(trace_id) != 32 or trace_id == "0" * 32 or len(span_id) != 16 or span_id == "0" * 16:
                    raise ValueError("OTLP span contains an invalid all-zero or malformed trace/span ID")
                start_ns = int(span.start_time_unix_nano)
                end_ns = int(span.end_time_unix_nano)
                if start_ns <= 0 or end_ns < start_ns:
                    raise ValueError(f"OTLP span {span_id} has invalid start/end timestamps")
                status_code = int(span.status.code) if span.HasField("status") else 0
                events = [{
                    "name": event.name,
                    "time_unix_nano": int(event.time_unix_nano),
                    "attributes": _attributes(event.attributes),
                } for event in span.events]
                links = [{
                    "trace_id": bytes(link.trace_id).hex(),
                    "span_id": bytes(link.span_id).hex(),
                    "trace_state": link.trace_state,
                    "attributes": _attributes(link.attributes),
                } for link in span.links]
                rows.append({
                    "span_id": span_id,
                    "trace_id": trace_id,
                    "parent_span_id": parent,
                    "name": span.name or "(unnamed span)",
                    "kind": int(span.kind),
                    "start_ns": start_ns,
                    "end_ns": end_ns,
                    "duration_ms": (end_ns - start_ns) / 1_000_000,
                    "status_code": status_code,
                    "status_message": span.status.message if span.HasField("status") else "",
                    "service_name": service,
                    "resource_json": json.dumps(resource, separators=(",", ":"), ensure_ascii=False),
                    "scope_name": scope_name,
                    "attributes_json": json.dumps(_attributes(span.attributes), separators=(",", ":"), ensure_ascii=False),
                    "events_json": json.dumps(events, separators=(",", ":"), ensure_ascii=False),
                    "links_json": json.dumps(links, separators=(",", ":"), ensure_ascii=False),
                    "received_ns": now_ns,
                })
    return rows


def _refresh_trace_summary(conn: sqlite3.Connection, trace_id: str, slow_ms: float = SLOW_TRACE_MS) -> None:
    rows = conn.execute("""SELECT span_id,parent_span_id,name,service_name,start_ns,end_ns,status_code
                            FROM spans WHERE trace_id=? ORDER BY start_ns, span_id""", (trace_id,)).fetchall()
    if not rows:
        conn.execute("DELETE FROM traces WHERE trace_id=?", (trace_id,))
        return
    ids = {row["span_id"] for row in rows}
    roots = [row for row in rows if not row["parent_span_id"] or row["parent_span_id"] not in ids]
    root = roots[0] if roots else rows[0]
    started_ns = min(row["start_ns"] for row in rows)
    ended_ns = max(row["end_ns"] for row in rows)
    duration_ms = max(0, ended_ns - started_ns) / 1_000_000
    status = "error" if any(row["status_code"] == 2 for row in rows) else ("slow" if duration_ms >= slow_ms else "ok")
    conn.execute("""INSERT INTO traces(trace_id,started_ns,ended_ns,root_span_id,root_span_name,root_service,duration_ms,status,span_count,updated_ns)
                    VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(trace_id) DO UPDATE SET started_ns=excluded.started_ns,ended_ns=excluded.ended_ns,
                    root_span_id=excluded.root_span_id,root_span_name=excluded.root_span_name,
                    root_service=excluded.root_service,duration_ms=excluded.duration_ms,status=excluded.status,
                    span_count=excluded.span_count,updated_ns=excluded.updated_ns""",
                 (trace_id, started_ns, ended_ns, root["span_id"], root["name"], root["service_name"],
                  duration_ms, status, len(rows), time.time_ns()))


def store_spans(rows: list[dict[str, Any]], path: str | Path = DB_PATH, slow_ms: float = SLOW_TRACE_MS) -> int:
    if not rows:
        return 0
    touched: set[str] = set()
    with connect_db(path) as conn:
        for row in rows:
            conn.execute("""INSERT INTO spans(span_id,trace_id,parent_span_id,name,kind,start_ns,end_ns,duration_ms,
                            status_code,status_message,service_name,resource_json,scope_name,attributes_json,
                            events_json,links_json,received_ns)
                            VALUES(:span_id,:trace_id,:parent_span_id,:name,:kind,:start_ns,:end_ns,:duration_ms,
                            :status_code,:status_message,:service_name,:resource_json,:scope_name,:attributes_json,
                            :events_json,:links_json,:received_ns)
                            ON CONFLICT(span_id) DO UPDATE SET trace_id=excluded.trace_id,parent_span_id=excluded.parent_span_id,
                            name=excluded.name,kind=excluded.kind,start_ns=excluded.start_ns,end_ns=excluded.end_ns,
                            duration_ms=excluded.duration_ms,status_code=excluded.status_code,status_message=excluded.status_message,
                            service_name=excluded.service_name,resource_json=excluded.resource_json,scope_name=excluded.scope_name,
                            attributes_json=excluded.attributes_json,events_json=excluded.events_json,links_json=excluded.links_json,
                            received_ns=excluded.received_ns""", row)
            touched.add(row["trace_id"])
        for trace_id in touched:
            _refresh_trace_summary(conn, trace_id, slow_ms)
    return len(rows)


def ingest_export(request: Any, path: str | Path = DB_PATH, slow_ms: float = SLOW_TRACE_MS) -> int:
    return store_spans(_span_rows(request), path, slow_ms)


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int((percentile / 100) * len(ordered) + 0.999999) - 1))
    return round(float(ordered[index]), 2)


def _range_start(minutes: int) -> int:
    return time.time_ns() - max(1, minutes) * 60 * 1_000_000_000


def overview_data(path: str | Path = DB_PATH, minutes: int = 60, slow_ms: float = SLOW_TRACE_MS, service: str = "") -> dict[str, Any]:
    start_ns = _range_start(minutes)
    with connect_db(path) as conn:
        if service:
            traces = conn.execute("""SELECT duration_ms,status,started_ns FROM traces WHERE started_ns>=?
                AND trace_id IN (SELECT trace_id FROM spans WHERE service_name=? AND start_ns>=?) ORDER BY started_ns""",
                (start_ns, service, start_ns)).fetchall()
        else:
            traces = conn.execute("SELECT duration_ms,status,started_ns FROM traces WHERE started_ns>=? ORDER BY started_ns", (start_ns,)).fetchall()
        service_count = conn.execute("SELECT COUNT(DISTINCT service_name) FROM spans WHERE start_ns>=?", (start_ns,)).fetchone()[0]
    durations = [row["duration_ms"] for row in traces]
    count = len(traces)
    error_count = sum(row["status"] == "error" for row in traces)
    slow_count = sum(row["duration_ms"] >= slow_ms for row in traces)
    bucket_count = min(24, max(8, int(minutes / 5)))
    bucket_ns = max(1, minutes * 60 * 1_000_000_000 // bucket_count)
    buckets: dict[int, list[Any]] = {}
    for row in traces:
        bucket = min(bucket_count - 1, max(0, (row["started_ns"] - start_ns) // bucket_ns))
        buckets.setdefault(int(bucket), []).append(row)
    series = []
    for index in range(bucket_count):
        bucket_rows = buckets.get(index, [])
        values = [float(row["duration_ms"]) for row in bucket_rows]
        errors = sum(row["status"] == "error" for row in bucket_rows)
        timestamp = start_ns + index * bucket_ns + bucket_ns // 2
        series.append({
            "timestamp": timestamp,
            "count": len(values),
            "error_rate": round(errors / len(values) * 100, 2) if values else None,
            "p50_ms": _percentile(values, 50),
            "p95_ms": _percentile(values, 95),
            "p99_ms": _percentile(values, 99),
        })
    return {
        "minutes": minutes,
        "requests_per_sec": round(count / (minutes * 60), 3),
        "p50_ms": _percentile(durations, 50),
        "p95_ms": _percentile(durations, 95),
        "p99_ms": _percentile(durations, 99),
        "error_rate": round(error_count / count * 100, 2) if count else 0,
        "trace_count": count,
        "error_count": error_count,
        "slow_count": slow_count,
        "active_services": int(service_count),
        "slow_threshold_ms": slow_ms,
        "series": series,
    }


def trace_list_data(path: str | Path = DB_PATH, minutes: int = 60, service: str = "", status: str = "", search: str = "", limit: int = 100, slow_ms: float = SLOW_TRACE_MS) -> list[dict[str, Any]]:
    clauses = ["started_ns>=?"]
    params: list[Any] = [_range_start(minutes)]
    if service:
        clauses.append("trace_id IN (SELECT trace_id FROM spans WHERE service_name=? AND start_ns>=?)")
        params.extend([service, params[0]])
    if status == "slow":
        clauses.append("duration_ms>=?"); params.append(slow_ms)
    elif status in {"ok", "error"}:
        clauses.append("status=?"); params.append(status)
    if search:
        pattern = f"%{search[:120]}%"
        clauses.append("(trace_id LIKE ? OR root_span_name LIKE ? OR root_service LIKE ? OR trace_id IN (SELECT trace_id FROM spans WHERE (name LIKE ? OR service_name LIKE ?) AND start_ns>=?))")
        params.extend([pattern, pattern, pattern, pattern, pattern, params[0]])
    params.append(max(1, min(500, int(limit))))
    query = "SELECT trace_id,root_span_name,root_service,status,duration_ms,span_count,started_ns FROM traces WHERE " + " AND ".join(clauses) + " ORDER BY started_ns DESC LIMIT ?"
    with connect_db(path) as conn:
        rows = conn.execute(query, params).fetchall()
    return [{
        "trace_id": row["trace_id"], "root_span_name": row["root_span_name"], "root_service": row["root_service"],
        "status": row["status"], "duration_ms": round(row["duration_ms"], 2), "span_count": row["span_count"],
        "started_ns": row["started_ns"],
    } for row in rows]


def trace_detail_data(trace_id: str, path: str | Path = DB_PATH) -> dict[str, Any] | None:
    with connect_db(path) as conn:
        summary = conn.execute("SELECT * FROM traces WHERE trace_id=?", (trace_id,)).fetchone()
        if not summary:
            return None
        spans = conn.execute("""SELECT span_id,parent_span_id,name,kind,start_ns,end_ns,duration_ms,status_code,
                                status_message,service_name,scope_name,attributes_json,events_json,links_json
                                FROM spans WHERE trace_id=? ORDER BY start_ns,span_id""", (trace_id,)).fetchall()
    return {
        "trace_id": summary["trace_id"], "root_span_name": summary["root_span_name"],
        "root_service": summary["root_service"], "status": summary["status"],
        "started_ns": summary["started_ns"], "duration_ms": round(summary["duration_ms"], 2),
        "span_count": summary["span_count"],
        "spans": [{
            "span_id": row["span_id"], "parent_span_id": row["parent_span_id"], "name": row["name"],
            "kind": row["kind"], "start_ns": row["start_ns"], "end_ns": row["end_ns"],
            "duration_ms": round(row["duration_ms"], 2), "status_code": row["status_code"],
            "status_message": row["status_message"], "service_name": row["service_name"],
            "scope_name": row["scope_name"], "attributes": json.loads(row["attributes_json"]),
            "events": json.loads(row["events_json"]), "links": json.loads(row["links_json"]),
        } for row in spans],
    }


def services_data(path: str | Path = DB_PATH, minutes: int = 60, slow_ms: float = SLOW_TRACE_MS) -> dict[str, Any]:
    since = _range_start(minutes)
    with connect_db(path) as conn:
        service_rows = conn.execute("""SELECT service_name,COUNT(*) AS span_count,
            SUM(CASE WHEN status_code=2 THEN 1 ELSE 0 END) AS error_count,
            GROUP_CONCAT(duration_ms) AS durations
            FROM spans WHERE start_ns>=? GROUP BY service_name ORDER BY span_count DESC,service_name""", (since,)).fetchall()
        edge_rows = conn.execute("""SELECT parent.service_name AS source,child.service_name AS target,COUNT(*) AS calls
            FROM spans child JOIN spans parent ON parent.trace_id=child.trace_id AND parent.span_id=child.parent_span_id
            WHERE child.start_ns>=? AND child.service_name<>parent.service_name
            GROUP BY parent.service_name,child.service_name ORDER BY calls DESC""", (since,)).fetchall()
    services = []
    for row in service_rows:
        values = [float(value) for value in row["durations"].split(",")] if row["durations"] else []
        p95 = _percentile(values, 95)
        services.append({
            "name": row["service_name"], "span_count": row["span_count"], "error_count": row["error_count"] or 0,
            "p50_ms": _percentile(values, 50), "p95_ms": p95,
            "status": "degraded" if (row["error_count"] or 0) > 0 or (p95 is not None and p95 >= slow_ms) else "healthy",
        })
    return {"services": services, "edges": [dict(row) for row in edge_rows]}


class OtlpTraceService(trace_service_pb2_grpc.TraceServiceServicer):
    def __init__(self, db_path: str | Path = DB_PATH, slow_ms: float = SLOW_TRACE_MS):
        self.db_path = db_path
        self.slow_ms = slow_ms

    def Export(self, request: Any, context: grpc.ServicerContext) -> Any:
        try:
            ingest_export(request, self.db_path, self.slow_ms)
            return trace_service_pb2.ExportTraceServiceResponse()
        except (ValueError, sqlite3.Error) as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))


def _read_body(handler: BaseHTTPRequestHandler) -> bytes:
    size = int(handler.headers.get("Content-Length", "0"))
    if size < 0 or size > MAX_BODY_BYTES:
        raise ValueError(f"Request body must be under {MAX_BODY_BYTES // 1024 // 1024} MB")
    raw = handler.rfile.read(size)
    encoding = handler.headers.get("Content-Encoding", "identity").lower()
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            raw = stream.read(MAX_BODY_BYTES + 1)
    elif encoding not in {"", "identity"}:
        raise ValueError(f"Unsupported Content-Encoding: {encoding}")
    if len(raw) > MAX_BODY_BYTES:
        raise ValueError(f"Decompressed request body exceeds {MAX_BODY_BYTES // 1024 // 1024} MB")
    return raw


class TraceMiniHandler(SimpleHTTPRequestHandler):
    db_path: str | Path = DB_PATH
    slow_ms: float = SLOW_TRACE_MS
    server_version = "trace-mini/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("ACCESS_LOG", "0") == "1":
            super().log_message(fmt, *args)

    def _json(self, status: int, data: Any) -> None:
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path == "/healthz":
                with connect_db(self.db_path) as conn:
                    span_count = conn.execute("SELECT COUNT(*) FROM spans").fetchone()[0]
                return self._json(200, {"ok": True, "stored_spans": span_count, "otlp_http": f"http://{OTLP_HOST}:{OTLP_HTTP_PORT}/v1/traces", "otlp_grpc": f"{OTLP_HOST}:{OTLP_GRPC_PORT}"})
            if parsed.path == "/api/overview":
                minutes = _safe_minutes(query)
                return self._json(200, overview_data(self.db_path, minutes, self.slow_ms, query.get("service", [""])[0]))
            if parsed.path == "/api/traces":
                minutes = _safe_minutes(query)
                return self._json(200, {"traces": trace_list_data(self.db_path, minutes, query.get("service", [""])[0], query.get("status", [""])[0], query.get("search", [""])[0], query.get("limit", ["100"])[0], self.slow_ms)})
            if parsed.path.startswith("/api/traces/"):
                trace_id = unquote(parsed.path.rsplit("/", 1)[-1]).lower()
                detail = trace_detail_data(trace_id, self.db_path)
                return self._json(200, detail) if detail else self._json(404, {"error": "trace not found"})
            if parsed.path == "/api/services":
                return self._json(200, services_data(self.db_path, _safe_minutes(query), self.slow_ms))
            if parsed.path.startswith("/api/"):
                return self._json(404, {"error": "not found"})
            return super().do_GET()
        except (ValueError, sqlite3.Error) as exc:
            return self._json(400, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/v1/traces":
            return self._json(404, {"error": "OTLP endpoint not found; traces are accepted at /v1/traces"})
        try:
            body = _read_body(self)
            content_type = self.headers.get("Content-Type", "application/x-protobuf").split(";", 1)[0].strip().lower()
            request = trace_service_pb2.ExportTraceServiceRequest()
            is_json = content_type in {"application/json", "application/x-json"}
            if is_json:
                json_format.Parse(body.decode("utf-8"), request)
            elif content_type in {"application/x-protobuf", "application/protobuf", "application/octet-stream"}:
                request.ParseFromString(body)
            else:
                return self._json(415, {"error": f"Unsupported Content-Type: {content_type}"})
            received = ingest_export(request, self.db_path, self.slow_ms)
            response = trace_service_pb2.ExportTraceServiceResponse()
            if is_json:
                response_body = json_format.MessageToJson(response).encode("utf-8")
                response_type = "application/json"
            else:
                response_body = response.SerializeToString()
                response_type = "application/x-protobuf"
            self.send_response(200)
            self.send_header("Content-Type", response_type)
            self.send_header("Content-Length", str(len(response_body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if response_body:
                self.wfile.write(response_body)
            print(f"OTLP/HTTP accepted {received} spans", flush=True)
        except (ValueError, UnicodeDecodeError, json_format.ParseError, zlib.error, sqlite3.Error) as exc:
            return self._json(400, {"error": str(exc)})


def _safe_minutes(query: dict[str, list[str]]) -> int:
    try:
        return max(1, min(10080, int(query.get("minutes", ["60"])[0])))
    except (TypeError, ValueError):
        return 60


def run() -> None:
    init_db(DB_PATH)
    old_spans, old_traces = prune_old_data(DB_PATH)
    if old_traces:
        print(f"Retention cleanup removed {old_traces} traces and {old_spans} spans", flush=True)
    stop_retention = threading.Event()
    def retention_loop() -> None:
        while not stop_retention.wait(6 * 60 * 60):
            removed_spans, removed_traces = prune_old_data(DB_PATH)
            if removed_traces:
                print(f"Retention cleanup removed {removed_traces} traces and {removed_spans} spans", flush=True)
    retention_thread = threading.Thread(target=retention_loop, name="retention-cleanup", daemon=True)
    retention_thread.start()
    handler = partial(TraceMiniHandler, directory=str(ROOT))
    http_server = ThreadingHTTPServer((APP_HOST, APP_PORT), handler)
    otlp_http_server = ThreadingHTTPServer((OTLP_HOST, OTLP_HTTP_PORT), handler)
    otlp_http_thread = threading.Thread(target=otlp_http_server.serve_forever, name="otlp-http", daemon=True)
    grpc_server = grpc.server(futures.ThreadPoolExecutor(max_workers=10), options=[("grpc.max_receive_message_length", MAX_BODY_BYTES)])
    trace_service_pb2_grpc.add_TraceServiceServicer_to_server(OtlpTraceService(DB_PATH, SLOW_TRACE_MS), grpc_server)
    grpc_port = grpc_server.add_insecure_port(f"{OTLP_HOST}:{OTLP_GRPC_PORT}")
    if not grpc_port:
        raise RuntimeError(f"Could not bind OTLP/gRPC at {OTLP_HOST}:{OTLP_GRPC_PORT}")
    otlp_http_thread.start()
    grpc_server.start()
    print(f"trace-mini UI/API: http://{APP_HOST}:{APP_PORT}", flush=True)
    print(f"OTLP/HTTP traces:  http://{OTLP_HOST}:{OTLP_HTTP_PORT}/v1/traces", flush=True)
    print(f"OTLP/gRPC traces:  {OTLP_HOST}:{OTLP_GRPC_PORT}", flush=True)
    print(f"SQLite database:   {DB_PATH}", flush=True)
    try:
        http_server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping trace-mini…", flush=True)
    finally:
        stop_retention.set()
        http_server.shutdown()
        http_server.server_close()
        otlp_http_server.shutdown()
        otlp_http_server.server_close()
        grpc_server.stop(grace=2).wait(timeout=4)
        retention_thread.join(timeout=1)


if __name__ == "__main__":
    run()
