"""
数据工具集。

元数据、列值探索和 SQL 执行都读取当前角色。
角色来自调用方放进上下文的 Principal，不来自模型参数。
execute_sql 在进库前经过 security.sql_gateway。
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
from langchain_core.tools import tool

from agent.attribution import attribute_latest
from agent.diagnosis import run_cross_object_diagnosis
from agent.frames import remember
from agent.sandbox import analyze_latest
from security.sql_gateway import (
    allowed_table_names,
    column_visibility,
    current_principal,
    execute_reviewed,
)

ROOT_DIR = Path(__file__).resolve().parent.parent


def _get_db_path() -> Path:
    rel = os.getenv("DUCKDB_PATH", "data/warehouse.duckdb")
    p = Path(rel)
    return p if p.is_absolute() else ROOT_DIR / p


def _connect_readonly() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(_get_db_path()), read_only=True)


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


@tool
def list_tables() -> str:
    """列出当前角色可以访问的表名及其行数，用于第一步了解有哪些可用数据表。"""
    allowed = allowed_table_names()
    if allowed is None:
        return "错误：当前角色无效，不能列出数据表。"
    allowed_lookup = {name.lower() for name in allowed}
    con = _connect_readonly()
    try:
        tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
    finally:
        con.close()
    lines = ["当前角色可以访问以下数据表："]
    for table in tables:
        if table.lower() not in allowed_lookup:
            continue
        counted = execute_reviewed(f"SELECT COUNT(*) AS cnt FROM {_quote(table)}")
        count = counted.rows[0][0] if counted.rows else "未知"
        lines.append(f"- {table}（可见约 {count} 行）")
    if len(lines) == 1:
        lines.append("- （没有可见的表）")
    return "\n".join(lines)


@tool
def get_table_schema(table_names: list[str]) -> str:
    """查看指定一张或多张表的字段名、字段类型及前 3 行样例数据。

    Args:
        table_names: 要查询结构的表名列表，例如 ["dws_sales_daily"]。
    """
    who = current_principal()
    allowed = {name.lower() for name in (allowed_table_names(who) or [])}
    con = _connect_readonly()
    try:
        available = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        described_by_table = {
            table: con.execute(f"DESCRIBE {_quote(table)}").fetchall()
            for table in table_names
            if table in available and table.lower() in allowed
        }
    finally:
        con.close()

    visible_names = sorted(name for name in available if name.lower() in allowed)
    chunks: list[str] = []
    for table in table_names:
        if table not in available:
            chunks.append(f"表 `{table}` 不存在。可用表：{visible_names}")
            continue
        if table.lower() not in allowed:
            chunks.append(f"表 `{table}` 不在当前角色的可访问范围内。")
            continue
        visible = []
        masked = []
        for column_name, column_type, *_rest in described_by_table[table]:
            visibility = column_visibility(table, column_name, who)
            if visibility == "deny":
                continue
            if visibility == "mask":
                masked.append(column_name)
                visible.append((column_name, f"{column_type}，返回时脱敏"))
            else:
                visible.append((column_name, column_type))
        col_lines = [f"  - {name} ({kind})" for name, kind in visible]
        sample_columns = [name for name, kind in visible if "脱敏" not in kind]
        if sample_columns:
            selected = ", ".join(_quote(name) for name in sample_columns)
            execution = execute_reviewed(
                f"SELECT {selected} FROM {_quote(table)} LIMIT 3",
                who,
            )
            if execution.rows:
                sample_text = "\n".join(
                    f"  {dict(zip(execution.columns, row))}" for row in execution.rows
                )
            else:
                sample_text = "  （没有样例行）"
        else:
            sample_text = "  （没有可展示的样例列）"
        masked_note = f"\n脱敏列：{masked}" if masked else ""
        chunks.append(
            f"### 表 `{table}`\n字段：\n"
            + "\n".join(col_lines)
            + f"{masked_note}\n前 3 行样例：\n{sample_text}"
        )
    return "\n\n".join(chunks)


@tool
def sample_column_values(table_name: str, column_name: str, limit: int = 20) -> str:
    """探索某张表某个维度列的真实去重枚举值（借鉴 Snowflake ReFoRCE 技巧）。
    在写 WHERE 条件过滤区域、品类、渠道、订单状态前，强烈建议先调用此工具确认真实值。

    Args:
        table_name: 表名，例如 "dws_sales_daily"。
        column_name: 列名，例如 "channel"。
        limit: 最多返回多少个去重值，默认 20。
    """
    who = current_principal()
    allowed = {name.lower() for name in (allowed_table_names(who) or [])}
    if table_name.lower() not in allowed:
        return f"错误：表 `{table_name}` 不在当前角色的可访问范围内。"
    visibility = column_visibility(table_name, column_name, who)
    if visibility == "mask":
        return f"错误：列 `{column_name}` 是脱敏列，不能探索原始枚举值。"
    if visibility == "deny":
        return f"错误：当前角色不能查询列 `{column_name}`。"
    con = _connect_readonly()
    try:
        available = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        matched = next((name for name in available if name.lower() == table_name.lower()), None)
        if matched is None:
            return f"错误：表 `{table_name}` 不存在。"
        cols = [c[0] for c in con.execute(f"DESCRIBE {_quote(matched)}").fetchall()]
        matched_column = next((name for name in cols if name.lower() == column_name.lower()), None)
        if matched_column is None:
            return f"错误：表 `{table_name}` 中不存在列 `{column_name}`，可用列：{sorted(cols)}"
    finally:
        con.close()
    execution = execute_reviewed(
        f"SELECT DISTINCT {_quote(matched_column)} FROM {_quote(matched)} "
        f"ORDER BY 1 LIMIT {int(limit)}",
        who,
    )
    if execution.decision.status == "denied":
        return execution.text
    vals = [row[0] for row in execution.rows]
    return f"表 `{table_name}` 列 `{column_name}` 的真实枚举值：{vals}"


@tool
def execute_sql(sql: str) -> str:
    """在只读 DuckDB 数仓中执行一条 SELECT SQL 并返回结果（最多展示 30 行）。
    如果 SQL 报错，会返回详细错误信息供你修正后重试。

    Args:
        sql: 待执行的 DuckDB 方言 SELECT SQL 语句。
    """
    execution = execute_reviewed(sql)
    if execution.decision.error_code == "COLUMN_FILTER_FORBIDDEN":
        return execution.text + (
            "\n若仅需展示脱敏手机号，且违规条件是你自行添加的，请修正一次再调用 execute_sql。"
            "直接 SELECT user_phone，去掉自行添加的 user_phone IS NOT NULL，"
            "保留 region 等合法筛选条件和 LIMIT。若用户明确要求按手机号筛选，"
            "请说明限制并停止，不得删除用户条件扩大范围。"
        )
    if execution.decision.status != "denied":
        remember(execution.columns, execution.rows)
    return execution.text


@tool
def attribute_change(
    metric: str,
    dimension: str,
    period_column: str,
    base_period: str,
    current_period: str,
) -> str:
    """用上一次 execute_sql 的原始结果做贡献度拆解。不要传入金额。

    Args:
        metric: 数值列名，例如 net_pay_amount。
        dimension: 拆解维度列名，例如 channel。
        period_column: 时期列名，例如 order_month。
        base_period: 对比期的真实值，例如 2026-09。
        current_period: 当前期的真实值，例如 2026-10。
    """
    return attribute_latest(metric, dimension, period_column, base_period, current_period)


@tool
def run_python_analysis(code: str) -> str:
    """对上一次 execute_sql 的 rows 做补充计算，并把结果赋给 result。

    不能 import，也不能写死业务数字。贡献度优先调用 attribute_change。

    Args:
        code: 使用变量 rows 的 Python 代码。rows 是 list[dict]。
    """
    return analyze_latest(code)


@tool
def diagnose_metric_change(
    metric: str,
    base_period: str,
    current_period: str,
    dimension: str = "channel",
    region: str | None = None,
    category: str | None = None,
) -> str:
    """按业务本体关系图（SalesSnapshot -> Order -> UserCohort）一次性完成跨对象下滑诊断，并在满足异常阈值时生成待人工审批的 Action 草稿。

    Args:
        metric: 指标名，支持 net_pay_amount 或 gmv。
        base_period: 对比期，格式 YYYY-MM，例如 2026-09。
        current_period: 当前期，格式 YYYY-MM，例如 2026-10。
        dimension: 拆解维度，支持 channel、category、region，默认 channel。
        region: 可选区域过滤，例如 华东。
        category: 可选品类过滤，例如 家电。
    """
    return run_cross_object_diagnosis(
        metric=metric,
        base_period=base_period,
        current_period=current_period,
        dimension=dimension,
        region=region,
        category=category,
    )


ALL_TOOLS = [
    list_tables,
    get_table_schema,
    sample_column_values,
    execute_sql,
    attribute_change,
    run_python_analysis,
    diagnose_metric_change,
]
