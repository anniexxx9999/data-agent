"""轻量业务本体（Object-Link-Rule-Action）单元测试。"""

from __future__ import annotations

from semantic.ontology import load_ontology
from semantic.resolver import load_catalog


def test_ontology_objects_and_links_load():
    ont = load_ontology()
    assert set(ont.objects.keys()) == {
        "Order",
        "SalesSnapshot",
        "UserCohort",
        "ChangeEvent",
        "CustomerTicket",
    }
    assert ont.objects["Order"].backing_table == "dwd_order_item"
    assert ont.objects["SalesSnapshot"].backing_table == "dws_sales_daily"
    assert ont.objects["UserCohort"].backing_table == "ads_user_retention"
    assert ont.objects["ChangeEvent"].backing_table == "dwd_change_events"
    assert ont.objects["CustomerTicket"].backing_table == "dwd_customer_tickets"


def test_ontology_metrics_align_with_catalog():
    ont = load_ontology()
    catalog = load_catalog()
    sales_metrics = set(ont.objects["SalesSnapshot"].metrics)
    assert sales_metrics == set(catalog.metrics.keys())


def test_find_join_path_between_objects():
    ont = load_ontology()
    path = ont.find_join_path("Order", "UserCohort")
    assert path is not None
    assert len(path) == 1
    assert path[0].name == "rolls_up_to_retention"
    assert "order_month" in path[0].join_keys

    # 反向查找也应连通
    rev = ont.find_join_path("UserCohort", "SalesSnapshot")
    assert rev is not None
    assert len(rev) == 1
    assert rev[0].name == "shares_segment_with_retention"


def test_diagnostic_rule_and_action_guardrails():
    ont = load_ontology()
    plan = ont.get_diagnostic_plan("net_pay_amount")
    assert plan is not None
    step_objects = [s["object"] for s in plan["steps"]]
    assert step_objects == ["SalesSnapshot", "Order", "UserCohort"]
    assert "不能断定退款因果" in plan["guardrail"]

    assert len(ont.actions) >= 1
    assert all(a["execution_mode"] == "human_approval_required" for a in ont.actions)
    summary = ont.render_summary()
    assert "Order" in summary and "open_refund_investigation" in summary
