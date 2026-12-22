"""通用集成架构测试：Webhook 适配器（签名/重试/回退）+ 对象状态写回与跨会话防重 + MCP Server。"""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
from fastapi.testclient import TestClient

from actions.adapters import MockTicketAdapter, WebhookActionAdapter, default_adapter
from actions.engine import (
    confirm_action,
    evaluate_and_create_draft,
    resolve_object_state,
)
from actions.models import ActionDraft, ActionStatus
from actions.store import ActionStore, canonical_slice_key
from agent.diagnosis import run_cross_object_diagnosis
from agent.frames import EvidenceSnapshot, reset_session, set_session
from app.server import app
from mcp_server import handle_jsonrpc_message
from security.sql_gateway import Principal, reset_principal, set_principal


def _sample_draft() -> ActionDraft:
    return ActionDraft(
        draft_id="act_wh_001",
        idempotency_key="idem-key-001",
        session_id="sess-wh",
        user_id="dir.1",
        role="national_director",
        action_name="open_refund_investigation",
        label="发起渠道退款异常排查工单",
        execution_mode="human_approval_required",
        status=ActionStatus.PENDING_APPROVAL.value,
        target_slice={"order_month": "2026-10", "region": "华东", "category": "家电", "channel": "wx_mini"},
        evidence={"net_pay_delta": -83547.85, "refund_rate_delta": 0.2115},
    )


def test_webhook_adapter_signature_retry_and_ticket_extraction(monkeypatch):
    monkeypatch.delenv("ACTION_WEBHOOK_URL", raising=False)
    assert isinstance(default_adapter(), MockTicketAdapter)

    seen_requests: list[httpx.Request] = []
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        seen_requests.append(request)
        if attempts["n"] == 1:
            return httpx.Response(503, text="temporary unavailable")
        return httpx.Response(200, json={"ticket_id": "JIRA-8899"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    secret = "top-secret-key"
    adapter = WebhookActionAdapter(
        url="https://hooks.example.test/tickets",
        secret=secret,
        max_retries=2,
        client=client,
    )
    ticket_id = adapter.execute(_sample_draft(), note="核查华东仓")
    assert ticket_id == "JIRA-8899"
    assert attempts["n"] == 2

    last_req = seen_requests[-1]
    body = last_req.content
    expected_sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    assert last_req.headers["X-Signature-256"] == expected_sig
    parsed = json.loads(body.decode("utf-8"))
    assert parsed["event"] == "data_agent.action.confirmed"
    assert parsed["operator_note"] == "核查华东仓"


def test_writeback_prevents_duplicate_cross_session_draft_and_allows_after_resolve(tmp_path):
    store = ActionStore(db_path=tmp_path / "wb.db", audit_path=tmp_path / "wb_audit.jsonl")

    # 会话 A：诊断并确认建单 -> 写回 IN_PROGRESS
    p_tok = set_principal(Principal(user_id="dir.a", role="national_director"))
    s_tok = set_session("sess-wb-A")
    try:
        run_cross_object_diagnosis(
            metric="net_pay_amount",
            base_period="2026-09",
            current_period="2026-10",
            dimension="channel",
            region="华东",
            category="家电",
            store=store,
        )
    finally:
        reset_session(s_tok)
        reset_principal(p_tok)

    draft_a = store.latest_for_session("sess-wb-A")
    assert draft_a is not None
    done_a = confirm_action(draft_a.draft_id, "dir.a", "national_director", "已派单", store=store)
    assert done_a.external_ticket_id is not None

    slice_key = canonical_slice_key(draft_a.target_slice)
    state = store.get_object_state(slice_key)
    assert state is not None and state["status"] == "IN_PROGRESS"

    # 会话 B：另一个同事再查同一切片 -> 感知在途状态，不再生成重复待审批草稿
    p_tok = set_principal(Principal(user_id="east.b", role="east_ops"))
    s_tok = set_session("sess-wb-B")
    try:
        report_b = run_cross_object_diagnosis(
            metric="net_pay_amount",
            base_period="2026-09",
            current_period="2026-10",
            dimension="channel",
            region="华东",
            category="家电",
            store=store,
        )
    finally:
        reset_session(s_tok)
        reset_principal(p_tok)

    assert "[action_draft]" not in report_b
    assert "处置中" in report_b
    assert done_a.external_ticket_id in report_b
    assert store.latest_for_session("sess-wb-B") is None

    # 结单回写为 RESOLVED 后，会话 C 可以重新生成草稿
    resolved = resolve_object_state(slice_key, "dir.a", "national_director", "包装已加固", store=store)
    assert resolved["status"] == "RESOLVED"

    p_tok = set_principal(Principal(user_id="dir.c", role="national_director"))
    s_tok = set_session("sess-wb-C")
    try:
        report_c = run_cross_object_diagnosis(
            metric="net_pay_amount",
            base_period="2026-09",
            current_period="2026-10",
            dimension="channel",
            region="华东",
            category="家电",
            store=store,
        )
    finally:
        reset_session(s_tok)
        reset_principal(p_tok)

    assert "[action_draft]" in report_c


def test_http_list_and_resolve_respect_role_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_AGENT_ACTIONS_DB", str(tmp_path / "api_wb.db"))
    monkeypatch.setenv("DATA_AGENT_ACTION_AUDIT_PATH", str(tmp_path / "api_wb_audit.jsonl"))
    store = ActionStore()

    for idx, region in enumerate(("华东", "华南"), start=1):
        snap = EvidenceSnapshot(
            session_id=f"sess-api-{idx}",
            role="national_director",
            user_id="dir.1",
            metric="net_pay_amount",
            base_period="2026-09",
            current_period="2026-10",
            target_slice={"order_month": "2026-10", "region": region, "category": "家电", "channel": "wx_mini"},
            net_pay_delta=-60000.0,
            refund_rate_base=0.04,
            refund_rate_current=0.24,
            refund_rate_delta=0.20,
            order_check_status="ok",
            cohort_check_status="ok",
        )
        d = evaluate_and_create_draft(snap, store=store)
        assert d is not None
        confirm_action(d.draft_id, "dir.1", "national_director", store=store)

    client = TestClient(app)
    east_actions = client.get("/api/actions", params={"role": "east_ops"}).json()["items"]
    assert len(east_actions) == 1
    assert east_actions[0]["target_slice"]["region"] == "华东"

    east_states = client.get("/api/objects/states", params={"role": "east_ops"}).json()["items"]
    assert len(east_states) == 1
    assert east_states[0]["target_slice"]["region"] == "华东"

    south_key = canonical_slice_key(
        {"order_month": "2026-10", "region": "华南", "category": "家电", "channel": "wx_mini"}
    )
    res_forbidden = client.post(
        "/api/objects/states/resolve",
        json={"slice_key": south_key, "user_id": "east.1", "role": "east_ops", "note": "尝试越权结单"},
    )
    assert res_forbidden.status_code == 403


def test_mcp_server_protocol_and_governed_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_AGENT_ACTIONS_DB", str(tmp_path / "mcp.db"))
    monkeypatch.setenv("DATA_AGENT_ACTION_AUDIT_PATH", str(tmp_path / "mcp_audit.jsonl"))
    monkeypatch.setenv("MCP_DEFAULT_ROLE", "east_ops")
    monkeypatch.setenv("MCP_DEFAULT_USER_ID", "mcp.east")

    init = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init is not None and init["result"]["serverInfo"]["name"] == "enterprise-data-agent-mcp"

    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names == {"get_ontology_overview", "query_warehouse", "diagnose_metric_change", "list_action_states"}

    # 1. 本体概览
    ov = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_ontology_overview", "arguments": {}}}
    )
    assert ov["result"]["isError"] is False
    assert "SalesSnapshot" in ov["result"]["content"][0]["text"]

    # 2. 安全网关拦截（east_ops 不能查 ods_orders）
    denied = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "query_warehouse", "arguments": {"sql": "SELECT COUNT(*) FROM ods_orders"}},
        }
    )
    assert denied["result"]["isError"] is True

    # 3. 跨对象诊断生成草稿（不自动执行写操作）
    diag = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "diagnose_metric_change",
                "arguments": {
                    "base_period": "2026-09",
                    "current_period": "2026-10",
                    "region": "华东",
                    "category": "家电",
                    "session_id": "mcp-s1",
                },
            },
        }
    )
    assert diag["result"]["isError"] is False
    assert "[action_draft]" in diag["result"]["content"][0]["text"]

    # 4. 列表回查
    states = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "list_action_states", "arguments": {}}}
    )
    parsed = json.loads(states["result"]["content"][0]["text"])
    assert parsed["role"] == "east_ops"
    assert len(parsed["recent_actions"]) == 1
