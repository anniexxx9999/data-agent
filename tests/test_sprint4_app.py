"""Sprint 4 页面与口径确认。澄清阶段不调用模型。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from agent.graph import build_agent_graph
from app.server import app
from app.service import extract_chart, set_graph


class FakeLLM:
    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return AIMessage(content="最终回答：已按锁定口径作答。")


@pytest.fixture(autouse=True)
def reset_graph():
    yield
    set_graph(None)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("agent.graph._build_llm", lambda: FakeLLM())
    set_graph(build_agent_graph())
    return TestClient(app)


def test_page_lists_both_roles(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "华东运营" in page.text
    assert "全国总监" in page.text
    assert "贡献度" in page.text


def test_ambiguous_sales_question_waits_for_a_choice(client):
    response = client.post(
        "/api/ask",
        json={"question": "2026年10月微信小程序的销售额是多少？", "role": "华东运营"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "clarify"
    assert body["role"] == "east_ops"
    assert {item["id"] for item in body["clarify"]["options"]} == {"gmv", "net_pay_amount"}

    resumed = client.post(
        f"/api/sessions/{body['thread_id']}/resume",
        json={"choice": "net_pay_amount"},
    )
    answer = resumed.json()
    assert answer["status"] == "answer"
    assert "实付" in answer["answer"] or "口径" in answer["answer"] or "最终回答" in answer["answer"]


def test_unknown_role_is_rejected(client):
    response = client.post("/api/ask", json={"question": "看一下销售", "role": "intern"})
    assert response.status_code == 400


def test_followup_reuses_conversation_and_confirmed_metric(client, monkeypatch):
    prompts = []

    class RecordingLLM(FakeLLM):
        def invoke(self, messages):
            prompts.append(messages)
            return AIMessage(content="<｜｜DSML｜｜ calls>")

    monkeypatch.setattr("agent.graph._build_llm", RecordingLLM)
    set_graph(build_agent_graph())
    initial = client.post("/api/ask", json={"question": "2026年10月微信小程序的销售额是多少？"}).json()
    thread_id = initial["thread_id"]
    client.post(f"/api/sessions/{thread_id}/resume", json={"choice": "gmv"})

    for question in ("那上个月呢？", "再看华东，10 月是多少？", "和 9 月比，按品类拆解。"):
        before = len(prompts)
        followup = client.post("/api/ask", json={"question": question, "thread_id": thread_id}).json()
        assert followup["thread_id"] == thread_id
        assert followup["status"] == "answer"
        assert "DSML" not in followup["answer"]
        assert len(prompts) > before
        assert "SUM(gmv)" in prompts[-1][0].content
        assert "微信小程序" in prompts[-1][1].content

    switched_role = client.post(
        "/api/ask", json={"question": "为什么下滑？", "thread_id": thread_id, "role": "east_ops"}
    ).json()
    assert switched_role["code"] == "THREAD_EXPIRED"


def test_feedback_is_written_locally(client, monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_AGENT_FEEDBACK_PATH", str(tmp_path / "feedback.jsonl"))
    response = client.post(
        "/api/feedback",
        json={"thread_id": "thread-1", "vote": "down", "reason": "口径错"},
    )
    assert response.status_code == 200
    saved = (tmp_path / "feedback.jsonl").read_text(encoding="utf-8")
    assert "口径错" in saved
    assert "down" in saved


@pytest.mark.parametrize(("question", "final_text", "expected_calls"), [
    ("华东家电实付净额按渠道看为什么下滑？", "其他渠道都在增长，退款导致下滑。", 2),
    ("华东家电实付净额为什么下滑？", "<｜｜DSML｜｜ calls>", 3),
])
def test_attribution_answer_keeps_all_declines_and_explains_limits(
    client, monkeypatch, question, final_text, expected_calls
):
    calls = []

    class AttributionLLM(FakeLLM):
        def invoke(self, messages):
            calls.append(messages)
            observed = {getattr(message, "name", None) for message in messages}
            if "execute_sql" not in observed:
                return AIMessage(content="", tool_calls=[{
                    "id": "query", "name": "execute_sql", "args": {"sql": """
                        SELECT channel, order_month, SUM(net_pay_amount) AS net_pay
                        FROM dws_sales_daily
                        WHERE region = '华东' AND category = '家电'
                          AND order_month IN ('2026-09', '2026-10')
                        GROUP BY channel, order_month
                    """},
                }])
            if "attribute_change" not in observed:
                return AIMessage(content="", tool_calls=[{
                    "id": "contribution", "name": "attribute_change", "args": {
                        "metric": "net_pay", "dimension": "channel", "period_column": "order_month",
                        "base_period": "2026-09", "current_period": "2026-10",
                    },
                }])
            return AIMessage(content=final_text)

    monkeypatch.setattr("agent.graph._build_llm", AttributionLLM)
    set_graph(build_agent_graph())
    body = client.post("/api/ask", json={"question": question}).json()
    assert len(calls) == expected_calls
    assert body["status"] == "answer"
    assert "wx_mini" in body["answer"] and "83,547.85" in body["answer"]
    assert "app_android" in body["answer"] and "7,407.76" in body["answer"]
    assert "证据不足以确认下滑的业务原因" in body["answer"]
    assert final_text not in body["answer"]
    assert "[chart]" not in body["answer"]
    assert body["chart"]["total_delta"] == -21781.78


def test_chart_payload_is_extracted_from_the_tool_text():
    chart = extract_chart(
        [
            {
                "name": "attribute_change",
                "content": '[chart]\n{"metric":"net_pay_amount","items":[{"key":"wx_mini","delta":-1}]}\n[/chart]',
            }
        ]
    )
    assert chart["items"][0]["key"] == "wx_mini"
