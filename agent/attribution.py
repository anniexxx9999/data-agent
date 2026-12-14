"""用查询结果做贡献度拆解。

输入只有列名和时期值。金额来自上一次 execute_sql 的原始行。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from agent.frames import latest_frame


@dataclass(frozen=True)
class ContributionItem:
    key: str
    base: float
    current: float
    delta: float
    share: float | None


@dataclass(frozen=True)
class Contribution:
    metric: str
    dimension: str
    period_column: str
    base_period: str
    current_period: str
    total_base: float
    total_current: float
    total_delta: float
    items: list[ContributionItem]

    def to_payload(self) -> dict:
        return {
            "metric": self.metric,
            "dimension": self.dimension,
            "period_column": self.period_column,
            "base_period": self.base_period,
            "current_period": self.current_period,
            "total_base": _money(self.total_base),
            "total_current": _money(self.total_current),
            "total_delta": _money(self.total_delta),
            "items": [
                {
                    "key": item.key,
                    "base": _money(item.base),
                    "current": _money(item.current),
                    "delta": _money(item.delta),
                    "share": None if item.share is None else round(item.share, 4),
                }
                for item in self.items
            ],
        }


def contribute(
    rows: list[dict],
    columns: list[str],
    metric: str,
    dimension: str,
    period_column: str,
    base_period: str,
    current_period: str,
) -> Contribution:
    for name in (metric, dimension, period_column):
        if name not in columns:
            known = "、".join(columns) if columns else "（无）"
            raise ValueError(f"结果里没有列 {name}。可用列：{known}")

    base_label = str(base_period)
    current_label = str(current_period)
    if base_label == current_label:
        raise ValueError("对比期和当前期不能是同一个值。")

    seen = sorted({_text(row.get(period_column)) for row in rows})
    if base_label not in seen or current_label not in seen:
        raise ValueError(
            f"没有同时包含 {base_label} 和 {current_label} 的行。时期列实际值：{seen}"
        )

    buckets: dict[str, dict[str, float]] = {}
    for row in rows:
        period = _text(row.get(period_column))
        if period not in {base_label, current_label}:
            continue
        key = _text(row.get(dimension)) or "（空）"
        bucket = buckets.setdefault(key, {base_label: 0.0, current_label: 0.0})
        bucket[period] += _number(row.get(metric))

    items: list[ContributionItem] = []
    for key, bucket in buckets.items():
        base = bucket[base_label]
        current = bucket[current_label]
        delta = current - base
        items.append(ContributionItem(key, base, current, delta, None))

    total_base = sum(item.base for item in items)
    total_current = sum(item.current for item in items)
    total_delta = total_current - total_base
    scored = [
        ContributionItem(
            item.key,
            item.base,
            item.current,
            item.delta,
            None if total_delta == 0 else item.delta / total_delta,
        )
        for item in items
    ]
    scored.sort(key=lambda item: item.delta)
    return Contribution(
        metric=metric,
        dimension=dimension,
        period_column=period_column,
        base_period=base_label,
        current_period=current_label,
        total_base=total_base,
        total_current=total_current,
        total_delta=total_delta,
        items=scored,
    )


def render_contribution(report: Contribution) -> str:
    lines = [
        (
            f"贡献度拆解：{report.metric}，按 {report.dimension}，"
            f"{report.base_period} → {report.current_period}"
        ),
        (
            f"合计：{_num(report.total_base)} → {_num(report.total_current)}，"
            f"变化 {_num(report.total_delta)}"
        ),
        _reading(report),
    ]
    for item in report.items:
        share = "净变化为 0" if item.share is None else f"相当于净变化的 {_pct(item.share)}"
        direction = "下降" if item.delta < 0 else "上升" if item.delta > 0 else "持平"
        lines.append(
            f"- {item.key}：{_num(item.base)} → {_num(item.current)}，"
            f"{direction} {_num(abs(item.delta))}，{share}"
        )
    payload = json.dumps(report.to_payload(), ensure_ascii=False)
    lines.append("[chart]")
    lines.append(payload)
    lines.append("[/chart]")
    return "\n".join(lines)


def attribute_latest(
    metric: str,
    dimension: str,
    period_column: str,
    base_period: str,
    current_period: str,
) -> str:
    frame = latest_frame()
    if frame is None:
        return "还没有查询结果。请先调用 execute_sql，再做贡献度拆解。"
    try:
        report = contribute(
            frame.rows,
            frame.columns,
            metric,
            dimension,
            period_column,
            base_period,
            current_period,
        )
    except ValueError as exc:
        return f"贡献度拆解失败：{exc}"
    return render_contribution(report)


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value)


def _number(value: object) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        try:
            return float(value)  # Decimal
        except (TypeError, ValueError) as exc:
            raise ValueError(f"指标值无法转成数字：{value}") from exc
    if isinstance(value, str):
        try:
            return float(value.replace(",", ""))
        except ValueError as exc:
            raise ValueError(f"指标值无法转成数字：{value}") from exc
    return float(value)


def _reading(report: Contribution) -> str:
    declines = [item for item in report.items if item.delta < 0]
    gains = [item for item in report.items if item.delta > 0]
    if not declines:
        return "没有下降的分组。"
    lead = min(declines, key=lambda item: item.delta)
    text = f"最大拖累是 {lead.key}，下降 {_num(abs(lead.delta))}。"
    if gains and report.total_delta < 0:
        offset = sum(item.delta for item in gains)
        names = "、".join(item.key for item in gains)
        text += f"{names} 合计上升 {_num(offset)}，抵消了部分下降，所以净变化小于单渠道降幅。"
    return text


def _money(value: float) -> float:
    return round(float(value), 2)


def _num(value: float) -> str:
    return f"{value:,.2f}"


def _pct(share: float) -> str:
    return f"{share * 100:.1f}%"
