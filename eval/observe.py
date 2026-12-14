"""本地 Trace。配置了 Langfuse 密钥时，再转发到官方 ingestion 接口。"""

from __future__ import annotations

import base64
import json
import os
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from time import time_ns
from urllib import request
from urllib.error import URLError

ROOT_DIR = Path(__file__).resolve().parent.parent
_active_trace = ContextVar("active_trace", default=None)


@contextmanager
def trace_turn(name: str):
    trace = {"id": uuid.uuid4().hex, "name": name, "start_ns": time_ns(), "spans": []}
    token = _active_trace.set(trace)
    try:
        yield trace
    finally:
        _active_trace.reset(token)
        trace["end_ns"] = time_ns()
        trace["export"] = export_trace(trace)
        try:
            _write(trace)
        except OSError:
            pass


def record_span(name: str, start_ns: int, **metadata):
    trace = _active_trace.get()
    if trace is not None:
        trace["spans"].append({
            "id": uuid.uuid4().hex[:16], "name": name, "start_ns": start_ns,
            "end_ns": time_ns(), "metadata": metadata,
        })


def trace_stats(trace):
    models = [span for span in trace["spans"] if span["name"] == "model"]
    sqls = [span for span in trace["spans"] if span["name"] == "sql"]
    total = trace["end_ns"] - trace["start_ns"]
    model_time = sum(span["end_ns"] - span["start_ns"] for span in models)
    sql_time = sum(span["metadata"]["elapsed_ms"] for span in sqls)
    usage = [span["metadata"].get("usage") for span in models]
    tokens = {
        key: sum(item.get(key, 0) for item in usage)
        for key in ("input", "output", "total")
    } if all(item and "total" in item for item in usage) else None
    return {
        "total_ms": total / 1_000_000, "model_ms": model_time / 1_000_000,
        "sql_ms": sql_time, "tokens": tokens, "model_calls": len(models),
        "sql_calls": len(sqls), "fallback": any(
            span["metadata"].get("fallback") for span in trace["spans"]
        ),
    }


def otlp_payload(trace):
    root = trace["id"][:16]

    def span_payload(span, parent=None):
        metadata = span.get("metadata", {})
        attributes = {
            "langfuse.observation.type": "generation" if span["name"] == "model" else "span",
            "langfuse.session.id": trace.get("session_id", ""),
        }
        for key, value in metadata.items():
            if value is None:
                continue
            attribute = {"model": "langfuse.observation.model.name",
                         "usage": "langfuse.observation.usage_details"}.get(
                key, f"langfuse.observation.metadata.{key}"
            )
            attributes[attribute] = value if isinstance(value, str) else json.dumps(value)
        if not parent and trace.get("stats"):
            attributes["langfuse.observation.output"] = json.dumps(trace["stats"])
        result = {
            "traceId": trace["id"], "spanId": span.get("span_id", span["id"]), "name": span["name"],
            "startTimeUnixNano": str(span["start_ns"]), "endTimeUnixNano": str(span["end_ns"]),
            "attributes": [{"key": key, "value": {"stringValue": value}}
                           for key, value in attributes.items()],
        }
        if parent:
            result["parentSpanId"] = parent
        return result

    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "data-agent"}}]},
        "scopeSpans": [{"scope": {"name": "data-agent"}, "spans": [
            span_payload({**trace, "span_id": root}),
            *(span_payload(span, root) for span in trace["spans"]),
        ]}],
    }]}


def export_trace(trace):
    trace["stats"] = trace_stats(trace)
    if not langfuse_configured():
        return "not_configured"
    token = base64.b64encode(f"{_public_key()}:{_secret_key()}".encode()).decode("ascii")
    req = request.Request(
        f"{_host()}/api/public/otel/v1/traces", data=json.dumps(otlp_payload(trace)).encode(),
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/json",
                 "x-langfuse-ingestion-version": "4"},
    )
    try:
        with request.urlopen(req, timeout=5) as response:
            body = json.loads(response.read() or "{}")
            if int(body.get("partialSuccess", {}).get("rejectedSpans", 0)):
                return "partial_rejection"
            return "accepted"
    except (URLError, OSError, ValueError) as exc:
        return f"http_{exc.code}" if hasattr(exc, "code") else type(exc).__name__


def emit_trace(name: str, *, user_id: str = "", session_id: str = "", input: dict | None = None, output: dict | None = None, metadata: dict | None = None) -> dict:
    record = {
        "type": "trace-create",
        "id": uuid.uuid4().hex,
        "trace_id": uuid.uuid4().hex,
        "timestamp": _now(),
        "name": name,
        "user_id": user_id,
        "session_id": session_id,
        "input": input or {},
        "output": output or {},
        "metadata": metadata or {},
    }
    _write(record)
    return record


def emit_score(trace_id: str, name: str, value: float, comment: str = "") -> dict:
    record = {
        "type": "score-create",
        "id": uuid.uuid4().hex,
        "trace_id": trace_id,
        "timestamp": _now(),
        "name": name,
        "value": value,
        "comment": comment[:200],
    }
    _write(record)
    _forward([record])
    return record


def langfuse_configured() -> bool:
    return bool(_public_key() and _secret_key() and _host())


def _write(record: dict) -> None:
    path = _trace_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _forward(records: list[dict]) -> None:
    if not langfuse_configured():
        return
    batch = []
    for record in records:
        if record["type"] == "trace-create":
            body = {
                "id": record["trace_id"],
                "timestamp": record["timestamp"],
                "name": record["name"],
                "userId": record["user_id"] or None,
                "sessionId": record["session_id"] or None,
                "input": record["input"],
                "output": record["output"],
                "metadata": record["metadata"],
            }
        else:
            body = {
                "id": record["id"],
                "traceId": record["trace_id"],
                "name": record["name"],
                "value": record["value"],
                "comment": record["comment"],
                "dataType": "NUMERIC",
            }
        batch.append(
            {
                "id": record["id"],
                "type": record["type"],
                "timestamp": record["timestamp"],
                "body": body,
            }
        )
    payload = json.dumps({"batch": batch}).encode("utf-8")
    token = base64.b64encode(f"{_public_key()}:{_secret_key()}".encode("utf-8")).decode("ascii")
    req = request.Request(
        f"{_host()}/api/public/ingestion",
        data=payload,
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=3) as response:
            response.read()
    except (URLError, TimeoutError, OSError):
        return


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _trace_path() -> Path:
    configured = os.getenv("DATA_AGENT_TRACE_PATH", "eval/reports/traces.jsonl").strip()
    path = Path(configured)
    return path if path.is_absolute() else ROOT_DIR / path


def _public_key() -> str:
    return os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()


def _secret_key() -> str:
    return os.getenv("LANGFUSE_SECRET_KEY", "").strip()


def _host() -> str:
    return (os.getenv("LANGFUSE_HOST", "").strip() or os.getenv("LANGFUSE_BASE_URL", "").strip()).rstrip("/")
