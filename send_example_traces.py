#!/usr/bin/env python3
"""Send clearly synthetic example traces to a local trace-mini OTLP/HTTP receiver."""
import argparse
import time
import uuid
from urllib.request import Request, urlopen

from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
from opentelemetry.proto.trace.v1 import trace_pb2


def add_service_group(request, service_name, spans):
    group = request.resource_spans.add()
    group.resource.attributes.add(key="service.name").value.string_value = service_name
    group.resource.attributes.add(key="deployment.environment.name").value.string_value = "local-example"
    group.scope_spans.add().scope.name = "trace-mini-example-generator"
    target = group.scope_spans[0].spans
    for span in spans:
        target.add().CopyFrom(span)
    return target


def make_trace(request_index, error=False):
    request = trace_service_pb2.ExportTraceServiceRequest()
    trace_id = uuid.uuid4().bytes
    root_id = uuid.uuid4().bytes[:8]
    child_id = uuid.uuid4().bytes[:8]
    start = time.time_ns() - (request_index * 125_000_000)
    duration = (760 if error else 95 + request_index * 14) * 1_000_000

    root_template = trace_pb2.Span()
    root_template.trace_id = trace_id
    root_template.span_id = root_id
    root_template.name = "POST /api/checkout"
    root_template.kind = trace_pb2.Span.SPAN_KIND_SERVER
    root_template.start_time_unix_nano = start
    root_template.end_time_unix_nano = start + duration
    root_template.attributes.add(key="http.request.method").value.string_value = "POST"
    root_template.attributes.add(key="http.route").value.string_value = "/api/checkout"
    root_template.status.code = trace_pb2.Status.STATUS_CODE_OK

    child_template = trace_pb2.Span()
    child_template.trace_id = trace_id
    child_template.span_id = child_id
    child_template.parent_span_id = root_id
    child_template.name = "authorize payment"
    child_template.kind = trace_pb2.Span.SPAN_KIND_CLIENT
    child_template.start_time_unix_nano = start + 12_000_000
    child_template.end_time_unix_nano = start + (duration * 78 // 100)
    child_template.attributes.add(key="rpc.system").value.string_value = "http"
    if error:
        child_template.status.code = trace_pb2.Status.STATUS_CODE_ERROR
        child_template.status.message = "example payment timeout"
        child_template.events.add(name="exception", time_unix_nano=child_template.end_time_unix_nano)
    else:
        child_template.status.code = trace_pb2.Status.STATUS_CODE_OK

    add_service_group(request, "checkout-api", [root_template])
    add_service_group(request, "payment-api", [child_template])
    return request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default="http://127.0.0.1:4318/v1/traces", help="OTLP/HTTP traces endpoint")
    parser.add_argument("--count", type=int, default=8, help="Number of example traces to send (1-100)")
    args = parser.parse_args()
    count = max(1, min(100, args.count))
    total = 0
    for index in range(count):
        payload = json_format.MessageToJson(make_trace(index, error=(index % 5 == 4))).encode("utf-8")
        request = Request(args.endpoint, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=5) as response:
            if response.status != 200:
                raise RuntimeError(f"OTLP receiver returned HTTP {response.status}")
        total += 2
    print(f"Sent {count} synthetic traces ({total} spans) to {args.endpoint}. These are example data.")


if __name__ == "__main__":
    main()
