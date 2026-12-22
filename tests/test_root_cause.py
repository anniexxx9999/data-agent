"""四阶真根因引擎单元测试：LMDI 精确守恒 + 三方交叉印证 + 确信度降级 + 权限脱敏。"""

from __future__ import annotations

from agent.root_cause import analyze_root_cause, lmdi_decompose
from security.sql_gateway import Principal, execute_reviewed
from semantic.validator import assert_semantic_consistency


def test_lmdi_five_factors_sum_exactly_to_total_delta():
    base = {
        "buyers": 72,
        "orders": 78,
        "order_amount": 251499.0,
        "paid_order_amount": 225000.0,
        "net_pay": 210967.78,
    }
    curr = {
        "buyers": 56,
        "orders": 60,
        "order_amount": 188236.0,
        "paid_order_amount": 136000.0,
        "net_pay": 127419.93,
    }
    factors = lmdi_decompose(base, curr)
    assert len(factors) == 5
    total_delta = curr["net_pay"] - base["net_pay"]
    reconstructed = sum(f.delta_amount for f in factors)
    assert abs(reconstructed - total_delta) <= 0.05


def test_east_appliance_wxmini_confirmed_root_cause():
    assert_semantic_consistency()
    who = Principal(user_id="dir.rc", role="national_director")
    ev = analyze_root_cause(
        base_period="2026-09",
        current_period="2026-10",
        target_slice={"region": "华东", "category": "家电", "channel": "wx_mini"},
        principal=who,
    )
    assert ev is not None
    assert ev.confidence == "CONFIRMED_ROOT_CAUSE"
    assert "🟢 已证实根因" in ev.confidence_label
    assert abs(sum(f.delta_amount for f in ev.factors) - ev.total_delta) <= 0.05
    assert any(c["event_id"] == "CHG-202610-01" for c in ev.change_events)
    assert ev.top_issue_tag == "logistics_damage"
    assert ev.top_issue_share is not None and ev.top_issue_share >= 0.50
    assert len(ev.sample_tickets) >= 1


def test_slice_without_change_event_downgrades_to_symptom_only():
    who = Principal(user_id="dir.rc", role="national_director")
    ev = analyze_root_cause(
        base_period="2026-08",
        current_period="2026-09",
        target_slice={"region": "华东", "category": "家电", "channel": "wx_mini"},
        principal=who,
    )
    assert ev is not None
    assert ev.confidence == "SYMPTOM_ONLY"
    assert "🟡 仅锁定症状" in ev.confidence_label
    assert len(ev.change_events) == 0


def test_rootcause_tables_enforce_rls_and_phone_masking():
    east = Principal(user_id="east.rc", role="east_ops")

    # 华东运营查询华南变更事件应返回 0 行（RLS 隔离）
    r_chg = execute_reviewed(
        "SELECT event_id FROM dwd_change_events WHERE region = '华南'", east
    )
    assert r_chg.decision.status != "denied"
    assert r_chg.row_count == 0

    # 华东运营查询客服工单手机号必须脱敏
    r_tk = execute_reviewed(
        "SELECT ticket_id, user_phone FROM dwd_customer_tickets LIMIT 3", east
    )
    assert r_tk.decision.status != "denied"
    assert r_tk.row_count > 0
    for _tid, phone in r_tk.rows:
        assert "****" in str(phone)
