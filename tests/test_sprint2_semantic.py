"""Sprint 2 语义层与 HITL 测试。不调用真实模型。"""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

from agent.graph import MAX_STEPS, build_agent_graph, route_after_resolve, should_force_final_answer
from semantic.resolver import canonicalize, resolve_question


class FakeLLM:
    def __init__(self):
        self.calls: list[list] = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.calls.append(messages)
        return AIMessage(content="最终回答：已按锁定口径作答。")


def test_sales_word_is_ambiguous():
    result = resolve_question("2026年10月微信小程序的销售额是多少？")
    assert result.needs_clarification is True
    assert result.pinned_metric is None
    assert [item["id"] for item in result.clarify_options] == ["gmv", "net_pay_amount"]
    assert result.sql_examples == ""


def test_explicit_gmv_inside_sales_question_is_a_choice():
    result = resolve_question("2026年10月微信小程序的销售额，按 GMV 算")
    assert result.needs_clarification is False
    assert result.pinned_metric == "gmv"


def test_net_pay_question_locks_metric_and_refund_definition():
    question = "2026年10月华东区家电实付金额为什么下滑了？按渠道拆解原因"
    result = resolve_question(question)
    assert result.needs_clarification is False
    assert result.pinned_metric == "net_pay_amount"
    assert "SUM(net_pay_amount)" in result.semantic_brief
    assert "SUM(refund_order_cnt)" in result.semantic_brief
    assert "region = '华东'" in result.sql_examples


def test_memory_does_not_reuse_sql_from_another_region():
    result = resolve_question("2026年10月华南区家电实付金额为什么下滑了？按渠道拆解原因")
    assert "region = '华东'" not in result.sql_examples


def test_trade_amount_is_currently_defined_as_gmv():
    # 这是当前的产品决定。若把「交易额」改成歧义词，这个断言要一起改。
    result = resolve_question("2026年10月微信小程序的交易额是多少？")
    assert result.needs_clarification is False
    assert result.pinned_metric == "gmv"


def test_channel_alias_is_mapped_but_not_trusted_blindly():
    result = resolve_question("2026年10月微信小程序的销售额是多少？", preset="net_pay_amount")
    assert "微信小程序 → wx_mini" in result.semantic_brief
    assert "sample_column_values" in result.semantic_brief


def test_canonicalize_accepts_id_label_and_index():
    options = resolve_question("销售额是多少").clarify_options
    assert canonicalize("2", options) == "net_pay_amount"
    assert canonicalize("实付净额", options) == "net_pay_amount"
    assert canonicalize("GMV 和实付都要", options) is None


def test_last_step_is_reserved_for_the_answer():
    assert should_force_final_answer(MAX_STEPS - 1) is False
    assert should_force_final_answer(MAX_STEPS) is True


def test_ambiguous_route_stops_at_clarify():
    assert route_after_resolve({"needs_clarification": True, "pinned_metric": None}) == "clarify"
    assert route_after_resolve({"needs_clarification": False, "pinned_metric": "gmv"}) == "agent"


def test_graph_asks_before_calling_the_model(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr("agent.graph._build_llm", lambda: fake)
    app = build_agent_graph()
    config = {"configurable": {"thread_id": "sprint2-clarify"}}
    question = "2026年10月微信小程序的销售额是多少？"
    list(
        app.stream(
            {"messages": [HumanMessage(content=question)], "step_count": 0},
            config,
            stream_mode="updates",
        )
    )

    assert fake.calls == []
    snapshot = app.get_state(config)
    assert snapshot.interrupts
    option_ids = {item["id"] for item in snapshot.interrupts[0].value["options"]}
    assert option_ids == {"gmv", "net_pay_amount"}

    list(app.stream(Command(resume="net_pay_amount"), config, stream_mode="updates"))
    system = fake.calls[0][0].content
    assert "指标 实付净额（net_pay_amount）" in system
    assert "不要改用 GMV" in system
    assert "wx_mini" in system
    assert any("口径确认：net_pay_amount" in getattr(message, "content", "") for message in fake.calls[0])
