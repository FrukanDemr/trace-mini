import json
import tempfile
import threading
import time
import unittest
import uuid
from concurrent import futures
from functools import partial
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode

import grpc
from google.protobuf import json_format
from http.server import ThreadingHTTPServer
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc

import server as trace_mini


class LocalHandler(trace_mini.TraceMiniHandler):
    db_path = "/tmp/trace-mini-test-placeholder.sqlite3"
    slow_ms = 100.0


class OtlpIngestionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="trace-mini-test-")
        self.db_path = Path(self.temp.name) / "test.sqlite3"
        trace_mini.init_db(self.db_path)
        handler_type = type("TestHandler", (LocalHandler,), {"db_path": self.db_path, "slow_ms": 100.0})
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), partial(handler_type, directory=str(trace_mini.ROOT)))
        self.http_thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.http_thread.start()
        self.http_port = self.http.server_address[1]

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.http_thread.join(timeout=2)
        self.temp.cleanup()

    @staticmethod
    def make_request():
        request = trace_service_pb2.ExportTraceServiceRequest()
        trace_id = uuid.uuid4().bytes
        start = time.time_ns() - 300_000_000
        parent_id = uuid.uuid4().bytes[:8]
        child_id = uuid.uuid4().bytes[:8]

        root_resource = request.resource_spans.add()
        root_resource.resource.attributes.add(key="service.name").value.string_value = "checkout-api"
        root_resource.resource.attributes.add(key="deployment.environment.name").value.string_value = "test"
        root_scope = root_resource.scope_spans.add()
        root_scope.scope.name = "trace-mini-test"
        root = root_scope.spans.add()
        root.trace_id = trace_id
        root.span_id = parent_id
        root.name = "POST /checkout"
        root.kind = 2
        root.start_time_unix_nano = start
        root.end_time_unix_nano = start + 80_000_000
        root.attributes.add(key="http.request.method").value.string_value = "POST"
        root.status.code = 1
        root.events.add(name="request.validated", time_unix_nano=start + 2_000_000)

        child_resource = request.resource_spans.add()
        child_resource.resource.attributes.add(key="service.name").value.string_value = "payment-api"
        child_scope = child_resource.scope_spans.add()
        child_scope.scope.name = "trace-mini-test"
        child = child_scope.spans.add()
        child.trace_id = trace_id
        child.span_id = child_id
        child.parent_span_id = parent_id
        child.name = "authorize payment"
        child.kind = 3
        child.start_time_unix_nano = start + 10_000_000
        child.end_time_unix_nano = start + 65_000_000
        child.attributes.add(key="payment.provider").value.string_value = "test-gateway"
        child.status.code = 2
        child.status.message = "simulated decline"
        return request, trace_id.hex()

    def post(self, path, body, content_type):
        conn = HTTPConnection("127.0.0.1", self.http_port, timeout=5)
        conn.request("POST", path, body=body, headers={"Content-Type": content_type})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, data

    def test_otlp_http_json_ingests_spans_and_apis_return_them(self):
        request, trace_id = self.make_request()
        body = json_format.MessageToJson(request).encode("utf-8")
        status, _ = self.post("/v1/traces", body, "application/json")
        self.assertEqual(status, 200)
        detail = trace_mini.trace_detail_data(trace_id, self.db_path)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["span_count"], 2)
        self.assertEqual(detail["root_service"], "checkout-api")
        self.assertEqual(detail["status"], "error")
        self.assertEqual(detail["spans"][1]["attributes"]["payment.provider"], "test-gateway")
        self.assertEqual(trace_mini.overview_data(self.db_path)["error_count"], 1)
        services = trace_mini.services_data(self.db_path)
        self.assertEqual({item["name"] for item in services["services"]}, {"checkout-api", "payment-api"})
        self.assertEqual(services["edges"][0]["source"], "checkout-api")
        self.assertEqual(services["edges"][0]["target"], "payment-api")

    def test_otlp_http_protobuf_and_duplicate_export_are_idempotent(self):
        request, trace_id = self.make_request()
        body = request.SerializeToString()
        self.assertEqual(self.post("/v1/traces", body, "application/x-protobuf")[0], 200)
        self.assertEqual(self.post("/v1/traces", body, "application/x-protobuf")[0], 200)
        detail = trace_mini.trace_detail_data(trace_id, self.db_path)
        self.assertEqual(detail["span_count"], 2)
        with trace_mini.connect_db(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM spans").fetchone()[0], 2)

    def test_otlp_grpc_export_ingests_spans(self):
        request, trace_id = self.make_request()
        grpc_server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        trace_service_pb2_grpc.add_TraceServiceServicer_to_server(trace_mini.OtlpTraceService(self.db_path, 100), grpc_server)
        port = grpc_server.add_insecure_port("127.0.0.1:0")
        grpc_server.start()
        try:
            with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
                stub = trace_service_pb2_grpc.TraceServiceStub(channel)
                response = stub.Export(request, timeout=5)
                self.assertIsInstance(response, trace_service_pb2.ExportTraceServiceResponse)
            self.assertEqual(trace_mini.trace_detail_data(trace_id, self.db_path)["span_count"], 2)
        finally:
            grpc_server.stop(grace=0).wait(timeout=3)

    def test_invalid_zero_id_is_rejected(self):
        request = trace_service_pb2.ExportTraceServiceRequest()
        group = request.resource_spans.add()
        group.resource.attributes.add(key="service.name").value.string_value = "invalid-service"
        span = group.scope_spans.add().spans.add()
        span.trace_id = b"\x00" * 16
        span.span_id = b"\x00" * 8
        span.name = "invalid"
        span.start_time_unix_nano = time.time_ns()
        span.end_time_unix_nano = span.start_time_unix_nano
        status, body = self.post("/v1/traces", request.SerializeToString(), "application/x-protobuf")
        self.assertEqual(status, 400)
        self.assertIn(b"invalid", body.lower())
        with trace_mini.connect_db(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM spans").fetchone()[0], 0)

    def test_health_and_trace_list_api(self):
        request, trace_id = self.make_request()
        self.assertEqual(self.post("/v1/traces", json_format.MessageToJson(request).encode(), "application/json")[0], 200)
        conn = HTTPConnection("127.0.0.1", self.http_port, timeout=5)
        conn.request("GET", "/healthz")
        response = conn.getresponse(); health=json.loads(response.read()); self.assertEqual(health["stored_spans"],2)
        conn.request("GET", "/api/traces?"+urlencode({"minutes":60,"service":"payment-api"}))
        response = conn.getresponse(); traces=json.loads(response.read())["traces"]
        conn.close()
        self.assertEqual(len(traces),1)
        self.assertEqual(traces[0]["trace_id"],trace_id)

    def test_retention_removes_complete_old_traces(self):
        request, trace_id = self.make_request()
        trace_mini.ingest_export(request, self.db_path)
        with trace_mini.connect_db(self.db_path) as conn:
            conn.execute("UPDATE traces SET started_ns=? WHERE trace_id=?", (1, trace_id))
        removed_spans, removed_traces = trace_mini.prune_old_data(self.db_path, retention_days=30)
        self.assertEqual((removed_spans, removed_traces), (2, 1))
        self.assertIsNone(trace_mini.trace_detail_data(trace_id, self.db_path))


if __name__ == "__main__":
    unittest.main()
