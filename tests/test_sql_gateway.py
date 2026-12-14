"""Sprint 3 SQL 网关测试。不调用模型。"""

from __future__ import annotations

import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.graph import build_agent_graph
from agent.tools import execute_sql, get_table_schema, list_tables, sample_column_values
from security.sql_gateway import (
    Principal,
    execute_reviewed,
    reset_principal,
    review_sql,
    set_principal,
)

EAST = Principal(user_id="east.user", role="east_ops")
DIRECTOR = Principal(user_id="hq.user", role="national_director")
REGION_SQL = """
SELECT region, ROUND(SUM(net_pay_amount), 2) AS net_pay
FROM dws_sales_daily
WHERE order_month = '2026-10'
GROUP BY region
ORDER BY region
"""


def test_plain_select_is_allowed_for_director():
    decision = review_sql("SELECT 1 AS ok", DIRECTOR)
    assert decision.status == "allowed"
    assert decision.error_code is None
    assert decision.policies == ["readonly"]


def test_with_select_is_allowed():
    decision = review_sql(
        "WITH src AS (SELECT region FROM dws_sales_daily) SELECT region FROM src",
        DIRECTOR,
    )
    assert decision.status in {"allowed", "rewritten"}
    assert decision.error_code is None


def test_drop_is_rejected():
    decision = review_sql("DROP TABLE dws_sales_daily", DIRECTOR)
    assert decision.status == "denied"
    assert decision.error_code == "READONLY_REQUIRED"
    assert "仅允许执行 SELECT" in decision.message


def test_delete_update_insert_and_alter_are_rejected():
    for sql in [
        "DELETE FROM dws_sales_daily",
        "UPDATE dws_sales_daily SET gmv = 0",
        "INSERT INTO dws_sales_daily VALUES (1)",
        "ALTER TABLE dws_sales_daily ADD COLUMN x INT",
    ]:
        decision = review_sql(sql, EAST)
        assert decision.status == "denied"
        assert decision.error_code == "READONLY_REQUIRED"


def test_multi_statement_injection_is_rejected():
    decision = review_sql(
        "SELECT region FROM dws_sales_daily; DROP TABLE dws_sales_daily",
        DIRECTOR,
    )
    assert decision.status == "denied"
    assert decision.error_code == "MULTI_STATEMENT"


def test_copy_pragma_and_attach_are_rejected():
    for sql in [
        "COPY dws_sales_daily TO 'out.csv'",
        "PRAGMA version",
        "ATTACH 'other.duckdb'",
    ]:
        decision = review_sql(sql, DIRECTOR)
        assert decision.status == "denied"
        assert decision.error_code == "READONLY_REQUIRED"


def test_file_scan_function_is_rejected():
    decision = review_sql("SELECT * FROM read_parquet('secret.parquet')", DIRECTOR)
    assert decision.status == "denied"
    assert decision.error_code == "UNSUPPORTED_SOURCE"


def test_unknown_role_is_rejected():
    decision = review_sql("SELECT 1", Principal("u", "intern"))
    assert decision.error_code == "ROLE_UNKNOWN"


def test_empty_sql_is_rejected():
    decision = review_sql("   ", EAST)
    assert decision.error_code == "PARSE_ERROR"


def test_role_alias_is_accepted():
    decision = review_sql("SELECT 1", Principal("u", "华东运营"))
    assert decision.status == "allowed"
    assert decision.role == "east_ops"


def test_east_ops_cannot_read_ods():
    decision = review_sql("SELECT order_id FROM ods_orders", EAST)
    assert decision.error_code == "TABLE_FORBIDDEN"


def test_east_ops_cannot_read_cost_but_director_can():
    denied = review_sql("SELECT unit_cost FROM dwd_order_item LIMIT 5", EAST)
    allowed = review_sql("SELECT unit_cost FROM dwd_order_item LIMIT 5", DIRECTOR)
    assert denied.error_code == "COLUMN_FORBIDDEN"
    assert allowed.status in {"allowed", "rewritten"}
    assert allowed.error_code is None


def test_phone_is_masked_and_cannot_be_filtered():
    selected = review_sql("SELECT user_phone FROM dwd_order_item LIMIT 5", DIRECTOR)
    filtered = review_sql(
        "SELECT region FROM dwd_order_item WHERE user_phone = '13800000000'",
        DIRECTOR,
    )
    assert selected.status == "rewritten"
    assert "LEFT" in selected.sql.upper()
    assert "****" in selected.sql
    assert filtered.error_code == "COLUMN_FILTER_FORBIDDEN"


def test_star_drops_hidden_columns_for_east_ops():
    decision = review_sql("SELECT * FROM dwd_order_item", EAST)
    assert decision.status == "rewritten"
    assert "unit_cost" not in decision.sql.lower()
    assert "gross_profit" not in decision.sql.lower()
    assert "****" in decision.sql
    assert "drop_column:unit_cost" in decision.policies
    assert "mask:user_phone" in decision.policies


def test_east_row_filter_survives_or_true_bypass():
    decision = review_sql(
        "SELECT region FROM dws_sales_daily WHERE region = '华南' OR 1 = 1",
        EAST,
    )
    assert decision.status == "rewritten"
    assert "region = '华东'" in decision.sql
    assert "华南" in decision.sql
    assert "1 = 1" in decision.sql
    assert "rls:region=华东" in decision.policies


def test_director_is_not_row_filtered():
    decision = review_sql(REGION_SQL, DIRECTOR)
    assert "华东'" not in decision.sql or decision.sql.count("华东") == 0
    assert "rls:" not in " ".join(decision.policies)


def test_detail_query_gets_limit_and_aggregate_does_not():
    detail = review_sql("SELECT order_id FROM dwd_order_item LIMIT 50000", DIRECTOR)
    aggregate = review_sql(REGION_SQL, DIRECTOR)
    assert "1000" in detail.sql
    assert "50000" not in detail.sql
    assert "limit:1000" in detail.policies
    assert "LIMIT" not in aggregate.sql.upper()


def test_cte_name_is_not_treated_as_a_physical_table():
    decision = review_sql(
        """
        WITH sales AS (
            SELECT region, SUM(gmv) AS gmv
            FROM dws_sales_daily
            GROUP BY region
        )
        SELECT region, gmv FROM sales
        """,
        EAST,
    )
    assert decision.error_code is None
    assert "region = '华东'" in decision.sql
    assert "TABLE_FORBIDDEN" not in (decision.message or "")


def test_join_wraps_each_physical_table():
    decision = review_sql(
        """
        SELECT d.region
        FROM dwd_order_item AS d
        JOIN dws_sales_daily AS s ON d.region = s.region
        LIMIT 10
        """,
        EAST,
    )
    assert decision.sql.count("region = '华东'") >= 2


def test_same_sales_sql_returns_different_regions_by_role():
    east = execute_reviewed(REGION_SQL, EAST)
    director = execute_reviewed(REGION_SQL, DIRECTOR)
    east_regions = {row[0] for row in east.rows}
    director_regions = {row[0] for row in director.rows}
    assert east.decision.status == "rewritten"
    assert east_regions == {"华东"}
    assert "华南" in director_regions
    assert len(director_regions) > 1


def test_or_true_cannot_read_another_region():
    result = execute_reviewed(
        "SELECT region FROM dws_sales_daily WHERE region = '华南' OR 1 = 1 GROUP BY region",
        EAST,
    )
    assert {row[0] for row in result.rows} == {"华东"}


def test_phone_result_is_masked():
    result = execute_reviewed("SELECT user_phone FROM dwd_order_item LIMIT 5", DIRECTOR)
    assert result.row_count > 0
    assert all("****" in str(row[0]) and not str(row[0]).isdigit() for row in result.rows)


def test_audit_record_has_required_fields(tmp_path):
    path = tmp_path / "gateway.jsonl"
    execute_reviewed("SELECT 1 AS ok", DIRECTOR, audit_path=path)
    record = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    for key in [
        "user_id",
        "role",
        "raw_sql",
        "rewritten_sql",
        "policy_applied",
        "status",
        "elapsed_ms",
        "row_count",
    ]:
        assert key in record
    assert record["user_id"] == "hq.user"
    assert record["role"] == "national_director"
    assert record["status"] == "allowed"
    assert record["row_count"] == 1


def test_execute_sql_tool_blocks_drop_without_a_role_argument():
    blocked = execute_sql.invoke({"sql": "DROP TABLE dws_sales_daily"})
    assert "仅允许执行 SELECT" in blocked


def test_schema_tools_hide_tables_and_sensitive_columns():
    token = set_principal(EAST)
    try:
        tables = list_tables.invoke({})
        schema = get_table_schema.invoke({"table_names": ["dwd_order_item"]})
        phone = sample_column_values.invoke(
            {"table_name": "dwd_order_item", "column_name": "user_phone"}
        )
        ods = get_table_schema.invoke({"table_names": ["ods_orders"]})
    finally:
        reset_principal(token)
    assert "dws_sales_daily" in tables
    assert "ods_orders" not in tables
    assert "unit_cost" not in schema
    assert "脱敏" in schema
    assert "不能探索" in phone or "脱敏" in phone
    assert "不在当前角色" in ods


def test_graph_uses_role_from_state_not_from_the_model(monkeypatch):
    class ToolThenAnswer:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            if any(isinstance(message, ToolMessage) for message in messages):
                return AIMessage(content="最终回答")
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call-1",
                        "name": "execute_sql",
                        "args": {
                            "sql": "SELECT region FROM dws_sales_daily GROUP BY region",
                            "role": "national_director",
                        },
                    }
                ],
            )

    monkeypatch.setattr("agent.graph._build_llm", lambda: ToolThenAnswer())
    app = build_agent_graph()
    config = {"configurable": {"thread_id": "sprint3-role"}}
    seen = []
    for event in app.stream(
        {
            "messages": [HumanMessage(content="各省实付看一下")],
            "step_count": 0,
            "user_id": "east.user",
            "role": "east_ops",
        },
        config,
        stream_mode="updates",
    ):
        seen.append(event)

    tool_text = []
    for event in seen:
        for payload in event.values():
            if not isinstance(payload, dict):
                continue
            for message in payload.get("messages") or []:
                if isinstance(message, ToolMessage):
                    tool_text.append(message.content)
    assert tool_text
    assert "华东" in tool_text[0]
    assert "华南" not in tool_text[0]


def test_phone_rejection_guides_scoped_retry():
    token = set_principal(EAST)
    try:
        sql = "SELECT user_phone FROM dwd_order_item WHERE region = '华东'"
        denied = execute_sql.invoke({"sql": sql + " AND user_phone IS NOT NULL LIMIT 3"})
        assert "只能按脱敏结果返回" in denied
        assert "保留 region" in denied and "不得删除用户条件" in denied
        assert "****" not in denied
        masked = execute_sql.invoke({"sql": sql + " LIMIT 3"})
        assert masked.count("****") >= 3
        forbidden = execute_sql.invoke({"sql": "SELECT unit_cost FROM dwd_order_item LIMIT 3"})
        assert "修正一次" not in forbidden
    finally:
        reset_principal(token)
