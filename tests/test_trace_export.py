import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from time import time_ns

from eval.observe import record_span, trace_turn


def test_turn_exports_linked_generation_and_sql_spans(monkeypatch, tmp_path):
    received = {}

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self):
            received["path"] = self.path
            received["version"] = self.headers["x-langfuse-ingestion-version"]
            received["payload"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    with HTTPServer(("127.0.0.1", 0), Collector) as server:
        monkeypatch.setenv("LANGFUSE_HOST", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "test-public")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "test-secret")
        monkeypatch.setenv("DATA_AGENT_TRACE_PATH", str(tmp_path / "traces.jsonl"))
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            with trace_turn("case") as trace:
                record_span("model", time_ns(), step=1, model="test-model",
                            usage={"input": 17, "output": 4, "total": 21})
                record_span("sql", time_ns(), elapsed_ms=0, status="allowed")
                record_span("contribution_answer", time_ns(), fallback=True)
        finally:
            server.shutdown()
            worker.join()

    assert trace["export"] == "accepted"
    assert trace["stats"]["tokens"]["total"] == 21
    assert trace["stats"]["fallback"]
    assert received["path"] == "/api/public/otel/v1/traces"
    assert received["version"] == "4"
    root, model, sql, fallback = received["payload"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    for child in (model, sql, fallback):
        assert child["traceId"] == root["traceId"]
        assert child["parentSpanId"] == root["spanId"]
    attributes = {attr["key"]: attr["value"]["stringValue"] for attr in model["attributes"]}
    assert attributes["langfuse.observation.type"] == "generation"
    assert json.loads(attributes["langfuse.observation.usage_details"])["total"] == 21
