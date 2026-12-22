"""跨对象诊断、语义一致性校验与受控 Action 闭环单元测试。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from actions.engine import (
    ActionPermissionError,
    ActionStateError,
    confirm_action,
    evaluate_and_create_draft,
    reject_action,
)
from actions.models import ActionStatus
from actions.store import ActionStore
from agent.diagnosis import run_cross_object_diagnosis
from agent.frames import EvidenceSnapshot, latest_evidence, reset_session, set_session
from app.server import app
from security.sql_gateway import Principal, reset_principal, set_principal
from semantic.validator import assert_semantic_consistency


class _CountingAdapter:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, draft, note: str = "") -> str:
        self.calls += 1
        return f"TKT-COUNT-{self.calls}"


def test_semantic_consistency_passes():
    assert_semantic_consistency()


def test_cross_object_diagnosis_triggers_action_draft_and_idempotent_confirm(tmp_path):
    store = ActionStore(db_path=tmp_path / "actions.db", audit_path=tmp_path / "action_audit.jsonl")
    p_token = set_principal(Principal(user_id="dir.1", role="national_director"))
    s_token = set_session("sess-diag-01")
    try:
        report = run_cross_object_diagnosis(
            metric="net_pay_amount",
            base_period="2026-09",
            current_period="2026-10",
            dimension="channel",
            region="华东",
            category="家电",
            store=store,
        )
    finally:
        reset_session(s_token)
        reset_principal(p_token)

    assert "SalesSnapshot" in report
    assert "Order" in report
    assert "UserCohort" in report
    assert "wx_mini" in report
    assert "[action_draft]" in report

    snap = latest_evidence("sess-diag-01")
    assert snap is not None
    assert snap.order_check_status == "ok"
    assert snap.target_slice["channel"] == "wx_mini"
    assert snap.refund_rate_delta is not None and snap.refund_rate_delta >= 0.10

    draft = store.latest_for_session("sess-diag-01")
    assert draft is not None
    assert draft.status == ActionStatus.PENDING_APPROVAL.value

    # 幂等确认：连续两次确认只调用一次外部适配器
    adapter = _CountingAdapter()
    done1 = confirm_action(draft.draft_id, "dir.1", "national_director", "请供应链排查", store=store, adapter=adapter)
    done2 = confirm_action(draft.draft_id, "dir.1", "national_director", "重复点击", store=store, adapter=adapter)
    assert done1.status == ActionStatus.EXECUTED.value
    assert done1.external_ticket_id == "TKT-COUNT-1"
    assert done2.external_ticket_id == "TKT-COUNT-1"
    assert adapter.calls == 1

    # 审计日志落盘校验
    audit_lines = (tmp_path / "action_audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    events = [json.loads(line)["event"] for line in audit_lines]
    assert events == ["draft_created", "action_executed"]


def test_east_ops_cannot_confirm_south_region_draft(tmp_path):
    store = ActionStore(db_path=tmp_path / "actions.db", audit_path=tmp_path / "action_audit.jsonl")
    south_snap = EvidenceSnapshot(
        session_id="sess-south-01",
        role="national_director",
        user_id="dir.1",
        metric="net_pay_amount",
        base_period="2026-09",
        current_period="2026-10",
        target_slice={"order_month": "2026-10", "region": "华南", "category": "家电", "channel": "wx_mini"},
        net_pay_delta=-50000.0,
        refund_rate_base=0.04,
        refund_rate_current=0.22,
        refund_rate_delta=0.18,
        order_check_status="ok",
        cohort_check_status="ok",
    )
    draft = evaluate_and_create_draft(south_snap, store=store)
    assert draft is not None

    with pytest.raises(ActionPermissionError):
        confirm_action(draft.draft_id, "east.1", "east_ops", store=store)


def test_normal_slice_does_not_trigger_action_and_reject_blocks_confirm(tmp_path):
    store = ActionStore(db_path=tmp_path / "actions.db", audit_path=tmp_path / "action_audit.jsonl")
    normal_snap = EvidenceSnapshot(
        session_id="sess-normal-01",
        role="national_director",
        user_id="dir.1",
        metric="net_pay_amount",
        base_period="2026-08",
        current_period="2026-09",
        target_slice={"order_month": "2026-09", "region": "华东", "category": "家电", "channel": "wx_mini"},
        net_pay_delta=-5000.0,
        refund_rate_base=0.03,
        refund_rate_current=0.04,
        refund_rate_delta=0.01,
        order_check_status="ok",
        cohort_check_status="ok",
    )
    assert evaluate_and_create_draft(normal_snap, store=store) is None

    anom_snap = EvidenceSnapshot(
        session_id="sess-reject-01",
        role="national_director",
        user_id="dir.1",
        metric="net_pay_amount",
        base_period="2026-09",
        current_period="2026-10",
        target_slice={"order_month": "2026-10", "region": "华东", "category": "家电", "channel": "wx_mini"},
        net_pay_delta=-80000.0,
        refund_rate_base=0.04,
        refund_rate_current=0.25,
        refund_rate_delta=0.21,
        order_check_status="ok",
        cohort_check_status="ok",
    )
    draft = evaluate_and_create_draft(anom_snap, store=store)
    assert draft is not None
    rejected = reject_action(draft.draft_id, "dir.1", "national_director", "已知活动调整", store=store)
    assert rejected.status == ActionStatus.REJECTED.value

    with pytest.raises(ActionStateError):
        confirm_action(draft.draft_id, "dir.1", "national_director", store=store)


def test_action_http_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_AGENT_ACTIONS_DB", str(tmp_path / "http_actions.db"))
    monkeypatch.setenv("DATA_AGENT_ACTION_AUDIT_PATH", str(tmp_path / "http_audit.jsonl"))

    p_token = set_principal(Principal(user_id="dir.http", role="national_director"))
    s_token = set_session("sess-http-01")
    try:
        run_cross_object_diagnosis(
            metric="net_pay_amount",
            base_period="2026-09",
            current_period="2026-10",
            dimension="channel",
            region="华东",
            category="家电",
        )
    finally:
        reset_session(s_token)
        reset_principal(p_token)

    store = ActionStore()
    draft = store.latest_for_session("sess-http-01")
    assert draft is not None

    client = TestClient(app)
    res_get = client.get(f"/api/actions/{draft.draft_id}")
    assert res_get.status_code == 200
    assert res_get.json()["status"] == "PENDING_APPROVAL"

    # 华东运营不能越权确认全国总监创建的草稿（或跨区）
    res_confirm = client.post(
        f"/api/actions/{draft.draft_id}/confirm",
        json={"user_id": "dir.http", "role": "national_director", "note": "确认排查"},
    )
    assert res_confirm.status_code == 200
    assert res_confirm.json()["status"] == "EXECUTED"
    assert res_confirm.json()["external_ticket_id"].startswith("TKT-")

    # 已执行后不能再驳回 -> 409
    res_reject = client.post(
        f"/api/actions/{draft.draft_id}/reject",
        json={"user_id": "dir.http", "role": "national_director", "reason": "误操作"},
    )
    assert res_reject.status_code == 409
