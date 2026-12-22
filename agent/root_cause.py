"""四阶真根因引擎（确定性数学分解 + 时空突变检测 + 三方交叉印证）。

严格恒等式（乘积精确等于实付净额 P）：
  P = B (下单人数)
    × (O / B) (人均下单数)
    × (A_all / O) (均单金额)
    × (A_paid / A_all) (有效成单金额率，受退款与取消影响)
    × (P / A_paid) (实付留存率，受满减/折扣影响)

通过 LMDI（对数平均迪氏指数法）将总净变化 P1 - P0 精确分摊到 5 个业务因子上，
保证 sum(delta_i) == P1 - P0（MECE 不重不漏），再结合内部变更事件与一线客诉原声
做三方交叉印证并输出 🟢 已证实根因 / 🟡 仅锁定症状 确信度分级。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from security.sql_gateway import Principal, execute_reviewed

ISSUE_TAG_LABELS = {
    "logistics_damage": "物流包装破损/运输摔损",
    "changed_mind": "拍错/七天无理由",
    "delivery_delay": "配送时效偏慢",
    "price_match": "活动后降价差价",
    "spec_mismatch": "尺寸/预期不符",
}


@dataclass(frozen=True)
class FactorContribution:
    key: str
    label: str
    base_value: float
    current_value: float
    delta_amount: float
    share: float | None


@dataclass(frozen=True)
class RootCauseEvidence:
    confidence: str          # "CONFIRMED_ROOT_CAUSE" | "SYMPTOM_ONLY"
    confidence_label: str    # "🟢 已证实根因" | "🟡 仅锁定症状（缺现场交叉证据）"
    total_delta: float
    factors: tuple[FactorContribution, ...]
    spike_date: str | None
    change_events: tuple[dict, ...]
    top_issue_tag: str | None
    top_issue_share: float | None
    top_issue_count: int
    total_tickets: int
    sample_tickets: tuple[dict, ...]
    summary_text: str


def _esc(val: str) -> str:
    return val.replace("'", "''")


def _log_mean(a: float, b: float) -> float:
    if a <= 0 or b <= 0:
        return 0.0
    if abs(a - b) < 1e-9:
        return a
    return (a - b) / (math.log(a) - math.log(b))


def lmdi_decompose(base: dict[str, float], curr: dict[str, float]) -> list[FactorContribution]:
    """基于精确 5 因子乘法恒等式的 LMDI 分解，确保各因子金额贡献加总严格等于总变化。"""
    p0 = float(base["net_pay"])
    p1 = float(curr["net_pay"])
    total_delta = p1 - p0

    def _factors(m: dict[str, float]) -> list[tuple[str, str, float]]:
        buyers = max(float(m["buyers"]), 1e-9)
        orders = max(float(m["orders"]), 1e-9)
        amt_all = max(float(m["order_amount"]), 1e-9)
        amt_paid = max(float(m["paid_order_amount"]), 1e-9)
        net_pay = max(float(m["net_pay"]), 1e-9)
        return [
            ("buyers", "下单人数（流量）", buyers),
            ("orders_per_buyer", "人均下单数（频次）", orders / buyers),
            ("avg_order_amount", "均单金额（客单价）", amt_all / orders),
            ("paid_amount_ratio", "有效成单率（退款/取消影响）", amt_paid / amt_all),
            ("pay_capture_ratio", "实付留存率（优惠折扣影响）", net_pay / amt_paid),
        ]

    f0 = _factors(base)
    f1 = _factors(curr)
    weight = _log_mean(p1, p0)

    items: list[FactorContribution] = []
    for (k, label, v0), (_, _, v1) in zip(f0, f1):
        delta = weight * math.log(v1 / v0) if (weight > 0 and v0 > 0 and v1 > 0) else 0.0
        share = None if abs(total_delta) < 1e-9 else delta / total_delta
        items.append(
            FactorContribution(
                key=k,
                label=label,
                base_value=round(v0, 4),
                current_value=round(v1, 4),
                delta_amount=round(delta, 2),
                share=None if share is None else round(share, 4),
            )
        )
    items.sort(key=lambda x: x.delta_amount)
    return items


def analyze_root_cause(
    base_period: str,
    current_period: str,
    target_slice: dict[str, str],
    principal: Principal,
) -> RootCauseEvidence | None:
    """对已锁定的异常切片执行 LMDI 五因子分解 + 日线突变检测 + 变更事件与客诉原声三方交叉印证。"""
    where_parts = [f"order_month IN ('{_esc(base_period)}', '{_esc(current_period)}')"]
    for col in ("region", "category", "channel"):
        if target_slice.get(col):
            where_parts.append(f"{col} = '{_esc(target_slice[col])}'")
    base_where = " AND ".join(where_parts)

    # 1. 从 dwd_order_item 拉取精确 5 因子聚合（严格经由 sql_gateway）
    sql_factors = (
        "SELECT order_month, "
        "COUNT(DISTINCT user_id) AS buyers, "
        "COUNT(*) AS orders, "
        "SUM(order_amount) AS order_amount, "
        "SUM(CASE WHEN order_status = 'paid' THEN order_amount ELSE 0 END) AS paid_order_amount, "
        "SUM(pay_amount) AS net_pay "
        f"FROM dwd_order_item WHERE {base_where} AND order_status != 'test' "
        "GROUP BY 1 ORDER BY 1"
    )
    f_exec = execute_reviewed(sql_factors, principal)
    if f_exec.decision.status == "denied" or len(f_exec.rows) < 2:
        return None
    by_m = {str(r[0]): dict(zip(f_exec.columns, r)) for r in f_exec.rows}
    if base_period not in by_m or current_period not in by_m:
        return None
    base_m = by_m[base_period]
    curr_m = by_m[current_period]
    factors = tuple(lmdi_decompose(base_m, curr_m))
    total_delta = round(float(curr_m["net_pay"]) - float(base_m["net_pay"]), 2)

    # 2. 日线退款突变点检测（dws_sales_daily）
    curr_where_parts = [f"order_month = '{_esc(current_period)}'"]
    for col in ("region", "category", "channel"):
        if target_slice.get(col):
            curr_where_parts.append(f"{col} = '{_esc(target_slice[col])}'")
    curr_where = " AND ".join(curr_where_parts)

    sql_daily = (
        "SELECT CAST(dt AS VARCHAR) AS dt, "
        "SUM(total_order_cnt) AS orders, "
        "SUM(refund_order_cnt) AS refunds "
        f"FROM dws_sales_daily WHERE {curr_where} "
        "GROUP BY 1 ORDER BY 1"
    )
    d_exec = execute_reviewed(sql_daily, principal)
    spike_date: str | None = None
    if d_exec.decision.status != "denied" and d_exec.rows:
        for dt_str, orders, refunds in d_exec.rows:
            if orders and refunds and (float(refunds) / float(orders)) >= 0.25:
                spike_date = str(dt_str)
                break

    # 3. 内部变更事件（dwd_change_events）
    sql_changes = (
        "SELECT event_id, CAST(event_date AS VARCHAR) AS event_date, event_type, summary "
        f"FROM dwd_change_events WHERE {curr_where} ORDER BY event_date"
    )
    c_exec = execute_reviewed(sql_changes, principal)
    change_events: list[dict] = []
    if c_exec.decision.status != "denied":
        change_events = [dict(zip(c_exec.columns, r)) for r in c_exec.rows]

    # 4. 客服客诉原声（dwd_customer_tickets，受 RLS 保护且不选敏感手机号）
    sql_tickets = (
        "SELECT ticket_id, CAST(dt AS VARCHAR) AS dt, issue_tag, complaint_text "
        f"FROM dwd_customer_tickets WHERE {curr_where} ORDER BY dt, ticket_id"
    )
    t_exec = execute_reviewed(sql_tickets, principal)
    tickets: list[dict] = []
    if t_exec.decision.status != "denied":
        tickets = [dict(zip(t_exec.columns, r)) for r in t_exec.rows]

    total_tickets = len(tickets)
    tag_counts: dict[str, int] = {}
    for tk in tickets:
        tag = str(tk.get("issue_tag") or "")
        tag_counts[tag] = tag_counts.get(tag, 0) + 1

    top_tag: str | None = None
    top_count = 0
    top_share: float | None = None
    if tag_counts:
        top_tag, top_count = max(tag_counts.items(), key=lambda kv: kv[1])
        top_share = round(top_count / total_tickets, 4)

    sample_tickets = tuple(
        tk for tk in tickets if (top_tag is None or tk.get("issue_tag") == top_tag)
    )[:3]

    # 5. 确信度硬规则：必须有变更事件 + 高聚集客诉原声（>=50% 且 >=3 条）才定级为 🟢 已证实根因
    has_change = len(change_events) > 0
    has_concentrated_tickets = top_share is not None and top_share >= 0.50 and top_count >= 3
    if has_change and has_concentrated_tickets:
        confidence = "CONFIRMED_ROOT_CAUSE"
        confidence_label = "🟢 已证实根因（数学分解 + 内部变更 + 一线客诉三方交叉印证）"
    else:
        confidence = "SYMPTOM_ONLY"
        confidence_label = "🟡 仅锁定症状（缺少内部变更或高聚集客诉原声印证，严禁推断业务根因）"

    lines = [
        f"确信度：{confidence_label}",
        f"LMDI 五因子精确分解（合计净变化 {total_delta:+,.2f} 元，加总严格相等）：",
    ]
    for fc in factors:
        pct = "—" if fc.share is None else f"{fc.share * 100:.1f}%"
        verdict = "主因" if fc.delta_amount < -10000 else ("次因" if fc.delta_amount < -1000 else "基本排除")
        lines.append(
            f"- [{verdict}] {fc.label}：贡献 {fc.delta_amount:+,.2f} 元（占净变化 {pct}，{fc.base_value:.4g} → {fc.current_value:.4g}）"
        )

    if spike_date:
        lines.append(f"- 首次异常日线突变日期：{spike_date}")
    if change_events:
        for ev in change_events:
            lines.append(f"- 内部变更事件 [{ev['event_id']} | {ev['event_date']}]：{ev['summary']}")
    else:
        lines.append("- 内部变更事件：当前切片未查到相关变更记录。")

    if total_tickets > 0 and top_tag is not None and top_share is not None:
        tag_cn = ISSUE_TAG_LABELS.get(top_tag, top_tag)
        lines.append(
            f"- 一线客诉原声聚集：{total_tickets} 条退款工单中，{top_count} 条（{top_share:.1%}）集中反映「{tag_cn}」"
        )
        for tk in sample_tickets:
            lines.append(f"  · [{tk['ticket_id']} | {tk['dt']}] {tk['complaint_text']}")
    else:
        lines.append("- 一线客诉原声：当前切片未查到对应客诉记录。")

    return RootCauseEvidence(
        confidence=confidence,
        confidence_label=confidence_label,
        total_delta=total_delta,
        factors=factors,
        spike_date=spike_date,
        change_events=tuple(change_events),
        top_issue_tag=top_tag,
        top_issue_share=top_share,
        top_issue_count=top_count,
        total_tickets=total_tickets,
        sample_tickets=sample_tickets,
        summary_text="\n".join(lines),
    )
