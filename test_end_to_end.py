"""End-to-end check of the runnable server, OTLP senders, and dashboard API."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import grpc
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc

ROOT = Path(__file__).resolve().parents[1]


def unused_ports(count: int) -> list[int]:
    sockets = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
        return [int(sock.getsockname()[1]) for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def get_json(url: str) -> dict:
    with urlopen(url, timeout=3) as response:
        return json.loads(response.read())


class RunnableServerEndToEndTests(unittest.TestCase):
    def test_live_server_accepts_http_and_grpc_and_serves_dashboard_data(self):
        with tempfile.TemporaryDirectory(prefix="trace-mini-e2e-") as temp_dir:
            app_port, http_port, grpc_port = unused_ports(3)
            env = os.environ.copy()
            env.update({
                "TRACE_DB_PATH": str(Path(temp_dir) / "live.sqlite3"),
                "APP_HOST": "127.0.0.1",
                "APP_PORT": str(app_port),
                "OTLP_HOST": "127.0.0.1",
                "OTLP_HTTP_PORT": str(http_port),
                "OTLP_GRPC_PORT": str(grpc_port),
                "RETENTION_DAYS": "0",
            })
            base_url = f"http://127.0.0.1:{app_port}"
            otlp_endpoint = f"http://127.0.0.1:{http_port}/v1/traces"
            process = subprocess.Popen(
                [sys.executable, "server.py"],
                cwd=ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        output = process.stdout.read() if process.stdout else ""
                        self.fail(f"server exited before readiness ({process.returncode}):\n{output}")
                    try:
                        health = get_json(f"{base_url}/healthz")
                        break
                    except (URLError, TimeoutError, OSError):
                        time.sleep(0.1)
                else:
                    self.fail("server did not become ready within 15 seconds")

                self.assertTrue(health["ok"])
                with urlopen(f"{base_url}/", timeout=3) as response:
                    page = response.read().decode("utf-8")
                self.assertIn("Recent traces", page)
                self.assertIn("Trace waterfall", page)

                send = subprocess.run(
                    [sys.executable, "examples/send_example_traces.py", "--count", "8", "--endpoint", otlp_endpoint],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(send.returncode, 0, send.stdout + send.stderr)
                self.assertIn("8 synthetic traces (16 spans)", send.stdout)

                # Exercise the actual gRPC listener started by server.py, too.
                grpc_request = trace_service_pb2.ExportTraceServiceRequest()
                resource = grpc_request.resource_spans.add()
                resource.resource.attributes.add(key="service.name").value.string_value = "grpc-smoke-service"
                scope = resource.scope_spans.add()
                scope.scope.name = "trace-mini-e2e"
                span = scope.spans.add()
                grpc_trace_id = uuid.uuid4().bytes
                span.trace_id = grpc_trace_id
                span.span_id = uuid.uuid4().bytes[:8]
                span.name = "grpc smoke request"
                span.start_time_unix_nano = time.time_ns() - 75_000_000
                span.end_time_unix_nano = time.time_ns()
                with grpc.insecure_channel(f"127.0.0.1:{grpc_port}") as channel:
                    stub = trace_service_pb2_grpc.TraceServiceStub(channel)
                    stub.Export(grpc_request, timeout=5)

                health = get_json(f"{base_url}/healthz")
                overview = get_json(f"{base_url}/api/overview?minutes=60")
                errors = get_json(f"{base_url}/api/traces?minutes=60&status=error")["traces"]
                slow = get_json(f"{base_url}/api/traces?minutes=60&status=slow")["traces"]
                search = get_json(f"{base_url}/api/traces?minutes=60&search=authorize%20payment")["traces"]
                services = get_json(f"{base_url}/api/services?minutes=60")

                self.assertEqual(health["stored_spans"], 17)
                self.assertEqual(overview["trace_count"], 9)
                self.assertEqual(overview["error_count"], 1)
                self.assertEqual(overview["slow_count"], 1)
                self.assertEqual(overview["active_services"], 3)
                self.assertEqual(len(errors), 1)
                self.assertEqual(len(slow), 1)
                self.assertEqual(len(search), 8)
                self.assertEqual(len(services["services"]), 3)
                self.assertEqual(len(services["edges"]), 1)
                detail = get_json(f"{base_url}/api/traces/{errors[0]['trace_id']}")
                self.assertEqual(detail["span_count"], 2)
                self.assertEqual(detail["status"], "error")
                self.assertEqual(len(detail["spans"]), 2)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                if process.stdout:
                    process.stdout.close()


if __name__ == "__main__":
    unittest.main()
