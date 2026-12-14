"""Sprint 1 原子工具单元测试（不消耗 LLM Token）。"""

from __future__ import annotations

from agent.tools import execute_sql, get_table_schema, list_tables, sample_column_values


def test_list_tables():
    out = list_tables.invoke({})
    assert "dws_sales_daily" in out
    assert "dwd_order_item" in out


def test_get_table_schema():
    out = get_table_schema.invoke({"table_names": ["dws_sales_daily"]})
    assert "net_pay_amount" in out
    assert "gmv" in out


def test_sample_column_values():
    out = sample_column_values.invoke({"table_name": "dws_sales_daily", "column_name": "channel"})
    assert "wx_mini" in out


def test_execute_sql_select_and_block_ddl():
    ok = execute_sql.invoke({"sql": "SELECT COUNT(*) AS cnt FROM dws_sales_daily"})
    assert "执行成功" in ok
    blocked = execute_sql.invoke({"sql": "DROP TABLE dws_sales_daily"})
    assert "仅允许执行 SELECT" in blocked


def test_execution_error_is_distinct_from_gateway_denial():
    bad_column = execute_sql.invoke({"sql": "SELECT no_such_column FROM dws_sales_daily"})
    assert "SQL 执行失败" in bad_column
    assert "no_such_column" in bad_column
    assert "请根据错误信息修正 SQL 后重试" in bad_column

    denied = execute_sql.invoke({"sql": "DROP TABLE dws_sales_daily"})
    assert "仅允许执行 SELECT" in denied
    assert "SQL 执行失败" not in denied
