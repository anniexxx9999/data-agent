"""跨对象确定性复合诊断工具（SalesSnapshot -> Order -> UserCohort）。

所有 SQL 均通过 security.sql_gateway.execute_reviewed 执行，天然继承行列级权限。
诊断完成后把真实查询数值写入 EvidenceSnapshot，并交由 actions.engine 评估是否生成待审批 Action 草稿。
"""

from __future__ import annotations

import json
import re

from actions.engine import evaluate_and_create_draft
from actions.store import ActionStore, canonical_slice_key
from agent.attribution import contribute, render_contribution
from agent.frames import EvidenceSnapshot, current_session, remember_evidence
from agent.root_cause import analyze_root_cause
from security.sql_gateway import current_principal, execute_reviewed
from semantic.ontology import load_ontology

ALLOWED_DIMENSIONS = {"channel", "category", "region"}
ALLOWED_METRICS = {"net_pay_amount", "gmv"}
PERIOD_RE = re.compile(r"^\d{4}-\d{2}$")


def _esc(val: str) -> str:
    return val.replace("'", "''")


def run_cross_object_diagnosis(
    metric: str,
    base_period: str,
    current_period: str,
    dimension: str = "channel",
    region: str | None = None,
    category: str | None = None,
    store: ActionStore | None = None,
) -> str:
    metric_name = (metric or "net_pay_amount").strip()
    dim = (dimension or "channel").strip()
    if metric_name not in ALLOWED_METRICS:
        return f"错误：跨对象诊断目前仅支持指标 {sorted(ALLOWED_METRICS)}，收到 `{metric_name}`。"
    if dim not in ALLOWED_DIMENSIONS:
        return f"错误：拆解维度仅支持 {sorted(ALLOWED_DIMENSIONS)}，收到 `{dim}`。"
    if not PERIOD_RE.match(base_period) or not PERIOD_RE.match(current_period):
        return "错误：base_period 和 current_period 必须是 YYYY-MM 格式，例如 2026-09 和 2026-10。"

    ont = load_ontology()
    plan = ont.get_diagnostic_plan("net_pay_amount") or {}
    path_order = ont.find_join_path("SalesSnapshot", "Order")
    path_cohort = ont.find_join_path("SalesSnapshot", "UserCohort")
    who = current_principal()
    session_id = current_session()

    # Step 1: SalesSnapshot (dws_sales_daily)
    where_parts = [f"order_month IN ('{_esc(base_period)}', '{_esc(current_period)}')"]
    if region:
        where_parts.append(f"region = '{_esc(region)}'")
    if category:
        where_parts.append(f"category = '{_esc(category)}'")
    where_sql = " AND ".join(where_parts)

    sql_sales = (
        f"SELECT order_month, {dim}, "
        f"ROUND(SUM({metric_name}), 2) AS {metric_name}, "
        f"SUM(total_order_cnt) AS total_order_cnt, "
        f"SUM(refund_order_cnt) AS refund_order_cnt "
        f"FROM dws_sales_daily WHERE {where_sql} "
        f"GROUP BY 1, 2 ORDER BY 1, 2"
    )
    sales_exec = execute_reviewed(sql_sales, who)
    if sales_exec.decision.status == "denied":
        return f"跨对象诊断受限（SalesSnapshot）：{sales_exec.text}"
    if not sales_exec.rows:
        return (
            f"在当前角色可见范围内未查到 {base_period} 与 {current_period} 的汇总数据"
            f"（条件：{where_sql}）。不能把空结果解读为零。"
        )

    sales_rows = [dict(zip(sales_exec.columns, row)) for row in sales_exec.rows]
    try:
        contrib = contribute(
            sales_rows,
            sales_exec.columns,
            metric=metric_name,
            dimension=dim,
            period_column="order_month",
            base_period=base_period,
            current_period=current_period,
        )
    except ValueError as exc:
        return f"贡献度拆解失败：{exc}"

    # 找到最大负向贡献切片
    top_drop = min(contrib.items, key=lambda item: item.delta)
    target_slice: dict[str, str] = {"order_month": current_period}
    if region:
        target_slice["region"] = region
    if category:
        target_slice["category"] = category
    target_slice[dim] = top_drop.key

    sql_queries = [sql_sales]

    # Step 2: Order (dwd_order_item) 下钻核实订单状态与退款率
    order_where = [
        f"order_month IN ('{_esc(base_period)}', '{_esc(current_period)}')",
        "order_status != 'test'",
    ]
    for k in ("region", "category", "channel"):
        if k in target_slice:
            order_where.append(f"{k} = '{_esc(target_slice[k])}'")
    sql_order = (
        "SELECT order_month, "
        "COUNT(*) AS total_orders, "
        "COUNT(*) FILTER (WHERE order_status = 'paid') AS paid_orders, "
        "COUNT(*) FILTER (WHERE order_status = 'refunded') AS refund_orders, "
        "ROUND(COUNT(*) FILTER (WHERE order_status = 'refunded') * 1.0 / NULLIF(COUNT(*), 0), 4) AS refund_rate, "
        "ROUND(AVG(order_amount), 2) AS avg_order_amount "
        f"FROM dwd_order_item WHERE {' AND '.join(order_where)} "
        "GROUP BY 1 ORDER BY 1"
    )
    sql_queries.append(sql_order)
    order_exec = execute_reviewed(sql_order, who)

    order_check_status = "ok"
    refund_base: float | None = None
    refund_curr: float | None = None
    refund_delta: float | None = None
    order_summary = ""

    if order_exec.decision.status == "denied":
        order_check_status = "restricted"
        order_summary = f"Order 明细核实受限：{order_exec.decision.message or '无表权限'}。"
    elif not order_exec.rows:
        order_check_status = "empty"
        order_summary = "Order 明细未返回对比数据。"
    else:
        by_month = {str(row[0]): dict(zip(order_exec.columns, row)) for row in order_exec.rows}
        b_row = by_month.get(base_period)
        c_row = by_month.get(current_period)
        if b_row and c_row:
            refund_base = float(b_row["refund_rate"] or 0.0)
            refund_curr = float(c_row["refund_rate"] or 0.0)
            refund_delta = refund_curr - refund_base
            order_summary = (
                f"核实切片 {target_slice}：\n"
                f"- {base_period}：总订单 {b_row['total_orders']} 单，退款 {b_row['refund_orders']} 单（退款率 {refund_base:.1%}），均单金额 {b_row['avg_order_amount']}\n"
                f"- {current_period}：总订单 {c_row['total_orders']} 单，退款 {c_row['refund_orders']} 单（退款率 {refund_curr:.1%}），均单金额 {c_row['avg_order_amount']}\n"
                f"- 退款率变化：{refund_delta:+.1%}"
            )
        else:
            order_check_status = "partial"
            order_summary = "Order 明细缺少其中一期对比数据，无法完整计算退款率变化。"

    # Step 3: UserCohort (ads_user_retention) 复购率对照
    cohort_where = [f"order_month IN ('{_esc(base_period)}', '{_esc(current_period)}')"]
    for k in ("region", "channel"):
        if k in target_slice:
            cohort_where.append(f"{k} = '{_esc(target_slice[k])}'")
    sql_cohort = (
        "SELECT order_month, "
        "SUM(active_buyers) AS active_buyers, "
        "SUM(repeat_buyers) AS repeat_buyers, "
        "ROUND(SUM(repeat_buyers) * 1.0 / NULLIF(SUM(active_buyers), 0), 4) AS repeat_rate "
        f"FROM ads_user_retention WHERE {' AND '.join(cohort_where)} "
        "GROUP BY 1 ORDER BY 1"
    )
    sql_queries.append(sql_cohort)
    cohort_exec = execute_reviewed(sql_cohort, who)

    cohort_check_status = "ok"
    repeat_base: float | None = None
    repeat_curr: float | None = None
    cohort_summary = ""

    if cohort_exec.decision.status == "denied":
        cohort_check_status = "restricted"
        cohort_summary = f"UserCohort 留存对照受限：{cohort_exec.decision.message or '无表权限'}。"
    elif not cohort_exec.rows:
        cohort_check_status = "empty"
        cohort_summary = "UserCohort 留存表未返回对比数据。"
    else:
        by_month = {str(row[0]): dict(zip(cohort_exec.columns, row)) for row in cohort_exec.rows}
        b_row = by_month.get(base_period)
        c_row = by_month.get(current_period)
        if b_row and c_row:
            repeat_base = float(b_row["repeat_rate"] or 0.0)
            repeat_curr = float(c_row["repeat_rate"] or 0.0)
            cohort_summary = (
                f"- {base_period}：活跃买家 {b_row['active_buyers']}，复购率 {repeat_base:.1%}\n"
                f"- {current_period}：活跃买家 {c_row['active_buyers']}，复购率 {repeat_curr:.1%}\n"
                f"- 复购率变化：{repeat_curr - repeat_base:+.1%}"
            )
        else:
            cohort_check_status = "partial"
            cohort_summary = "UserCohort 缺少其中一期数据。"

    # 写入防篡改 EvidenceSnapshot，并评估受控 Action
    snapshot = EvidenceSnapshot(
        session_id=session_id,
        role=who.role,
        user_id=who.user_id,
        metric=metric_name,
        base_period=base_period,
        current_period=current_period,
        target_slice=target_slice,
        net_pay_delta=top_drop.delta,
        refund_rate_base=refund_base,
        refund_rate_current=refund_curr,
        refund_rate_delta=refund_delta,
        order_check_status=order_check_status,
        cohort_check_status=cohort_check_status,
        sql_queries=tuple(sql_queries),
        repeat_rate_base=repeat_base,
        repeat_rate_current=repeat_curr,
    )
    remember_evidence(snapshot)
    root_cause = analyze_root_cause(base_period, current_period, target_slice, who)
    active_store = store or ActionStore()
    active_state = active_store.get_object_state(canonical_slice_key(target_slice))
    draft = evaluate_and_create_draft(snapshot, store=active_store)

    # 组装结构化报告
    join_order_keys = ", ".join(path_order[0].join_keys) if path_order else "N/A"
    join_cohort_keys = ", ".join(path_cohort[0].join_keys) if path_cohort else "N/A"
    sections = [
        "### 1. 现象定位（SalesSnapshot）",
        render_contribution(contrib),
        f"\n### 2. 明细核实（Order | Object-Link 关联键：{join_order_keys}）",
        order_summary,
        f"\n### 3. 留存对照（UserCohort | Object-Link 关联键：{join_cohort_keys}）",
        cohort_summary,
    ]
    if root_cause is not None:
        sections.append("\n### 3.5 四阶真根因分析（LMDI 五因子分解 + 变更/客诉交叉印证）")
        sections.append(root_cause.summary_text)
    if order_check_status != "ok":
        sections.append(f"\n[护栏提示] {plan.get('guardrail', '明细未核实，不可直接断定因果。')}")

    if draft is not None:
        sections.append(
            f"\n### 4. 建议受控动作（待人工确认）\n"
            f"- 动作：{draft.label}（`{draft.action_name}`）\n"
            f"- 草稿 ID：`{draft.draft_id}` | 状态：`{draft.status}` | 模式：`{draft.execution_mode}`\n"
            f"- 说明：系统不会自动提交外部工单，请确认或驳回该草稿。\n"
            f"[action_draft]{json.dumps(draft.to_public_dict(), ensure_ascii=False)}[/action_draft]"
        )
    elif active_state and active_state.get("status") == "IN_PROGRESS":
        sections.append(
            f"\n### 4. 对象在途状态（状态写回感知）\n"
            f"- 该业务切片已处于「处置中」状态，关联工单：`{active_state.get('external_ticket_id')}`"
            f"（由 `{active_state.get('updated_by')}` 于 {active_state.get('updated_at')} 发起），无需重复建单。"
        )

    return "\n".join(sections)
