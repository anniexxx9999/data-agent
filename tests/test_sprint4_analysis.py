"""Sprint 4 贡献度与沙箱。不调用模型。"""

from __future__ import annotations

import json

import pytest

from agent.frames import clear_frames, remember, reset_session, set_session
from agent.sandbox import SandboxError, run_analysis
from agent.tools import attribute_change, execute_sql, run_python_analysis
from security.sql_gateway import Principal, execute_reviewed

EAST_APPLIANCE_SQL = """
SELECT order_month,
       channel,
       ROUND(SUM(net_pay_amount), 2) AS net_pay_amount
FROM dws_sales_daily
WHERE region = '华东'
  AND category = '家电'
  AND order_month IN ('2026-09', '2026-10')
GROUP BY order_month, channel
"""


def _use(session: str):
    clear_frames()
    return set_session(session)


def test_contribution_uses_sql_rows_and_names_wx_mini():
    token = _use("east-appliance")
    try:
        execution = execute_reviewed(EAST_APPLIANCE_SQL, Principal("east.user", "east_ops"))
        assert execution.decision.status != "denied"
        assert "region = '华东'" in execution.decision.sql
        remember(execution.columns, execution.rows)
        text = attribute_change.invoke(
            {
                "metric": "net_pay_amount",
                "dimension": "channel",
                "period_column": "order_month",
                "base_period": "2026-09",
                "current_period": "2026-10",
            }
        )
    finally:
        reset_session(token)

    payload = json.loads(text.split("[chart]")[1].split("[/chart]")[0])
    worst = payload["items"][0]
    assert worst["key"] == "wx_mini"
    assert worst["delta"] < 0
    assert worst["share"] > 0.4
    assert "最大拖累是 wx_mini" in text
    assert "抵消了部分下降" in text
    assert "25000" not in text


def test_execute_sql_feeds_attribute_change_without_a_number_argument():
    token = _use("tool-chain")
    try:
        listed = execute_sql.invoke({"sql": EAST_APPLIANCE_SQL})
        assert "执行成功" in listed
        text = attribute_change.invoke(
            {
                "metric": "net_pay_amount",
                "dimension": "channel",
                "period_column": "order_month",
                "base_period": "2026-09",
                "current_period": "2026-10",
            }
        )
    finally:
        reset_session(token)
    assert "wx_mini" in text
    assert "贡献度拆解" in text


def test_attribute_change_asks_for_sql_when_no_rows_exist():
    token = _use("empty-frame")
    try:
        text = attribute_change.invoke(
            {
                "metric": "net_pay_amount",
                "dimension": "channel",
                "period_column": "order_month",
                "base_period": "2026-09",
                "current_period": "2026-10",
            }
        )
    finally:
        reset_session(token)
    assert "execute_sql" in text


def test_sandbox_sums_rows_and_rejects_invented_numbers():
    token = _use("sandbox")
    try:
        remember(["net_pay"], [(10,), (5,)])
        total = run_python_analysis.invoke(
            {
                "code": "total = 0\nfor row in rows:\n    total = total + row.get('net_pay')\nresult = total"
            }
        )
        invented = run_python_analysis.invoke({"code": "result = 25000"})
        as_text = run_python_analysis.invoke({"code": "result = int('25000')"})
        imported = run_python_analysis.invoke({"code": "import os\nresult = 1"})
        hidden = run_python_analysis.invoke({"code": "result = rows.__class__"})
        looping = run_python_analysis.invoke({"code": "while True:\n    result = 1"})
        with pytest.raises(SandboxError, match="open"):
            run_analysis("result = open('x')", [{"net_pay": 1}])
    finally:
        reset_session(token)
    assert "15" in total
    assert "写死" in invented
    assert "写死" in as_text
    assert "拒绝" in imported
    assert "拒绝" in hidden
    assert "拒绝" in looping
