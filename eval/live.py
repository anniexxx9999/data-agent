"""Evaluate live model conversations against independently calculated warehouse totals."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
from dotenv import load_dotenv
from langchain_core.messages import HumanMessage
from sqlglot import exp, parse_one

from app.service import ask, get_graph, resume
from eval.observe import trace_turn

ROOT = Path(__file__).resolve().parents[1]
MONTHS = ("2026-09", "2026-10")
GMV_TURNS = (
    ("2026年10月微信小程序的销售额是多少？请用精确到分的元金额回答。", "2026-10", None, None),
    ("那上个月是多少？请用精确到分的元金额回答。", "2026-09", None, None),
    ("再看华东，10 月是多少？请用精确到分的元金额回答。", "2026-10", "华东", None),
    ("现在和 9 月比，按品类拆解。核心结论请写净变化金额和最大下降品类及其下降金额，精确到分。",
     None, "华东", "category"),
)
NET_TURN = (
    "2026年10月华东家电实付净额比9月如何变化？按渠道拆解。"
    "核心结论请写净变化金额和最大下降渠道及其下降金额，精确到分。"
    "是不是退款变多导致的？请说明业务原因，并列出所有下滑渠道及其下降金额。",
    None, "华东", "channel",
)
CHANNEL_LABELS = {"wx_mini": ("微信小程序", "小程序"), "app_android": ("安卓",),
                  "app_ios": ("iOS", "苹果"), "web": ("网页",)}
CAUSE_TOPIC = re.compile(r"退款|退货|取消|质量|履约|物流|发货|促销|折扣|流量|客单价|转化|支付单")
CAUSE_CLAIM = re.compile(r"导致|造成|引发|归因于|所致|拖累了|放大了?|源于|驱动|主因|根因|原因是|带来的?")
UNCERTAIN = re.compile(r"不能|无法|不足以|尚未|未能|并非|不等于|只能|可能|假设|待验证|排查|核实|是否|未证实")
LIMITATION = re.compile(r"(?:不能|无法|不足以|尚不能|未能|不等于).{0,30}(?:因果|根因|证明|断定|判定|归因|确认|判断|确定|说明)")
OTHER_CHANNELS_GROW = re.compile(
    r"(?:其他|其余|剩余)(?:所有)?渠道[^，。；\n]{0,12}(?:增长|上涨|上升|正增长)"
    r"|(?:唯一|仅有|只有)[^。；\n]{0,20}(?:下滑|下降|负贡献|下跌)的?渠道"
    r"|(?:只有|仅有)(?:微信)?小程序[^，。；\n]{0,10}(?:下滑|下降|负贡献|下跌)"
)


def cents(value):
    return Decimal(str(value)).quantize(Decimal("0.01"))


def gold(db, metric, month, region, dimension):
    value = "order_amount" if metric == "gmv" else "CASE WHEN order_status = 'paid' THEN pay_amount ELSE 0 END"
    group = dimension or "CAST('合计' AS VARCHAR)"
    return {
        (period, str(key)): cents(amount)
        for period, key, amount in db.execute(
            f"""SELECT strftime(dt, '%Y-%m'), {group}, SUM(CAST(({value}) AS DECIMAL(18,2)))
            FROM ods_orders
            WHERE order_status <> 'test' AND dt >= DATE '2026-09-01' AND dt < DATE '2026-11-01'
              AND (? IS NULL OR strftime(dt, '%Y-%m') = ?)
              AND (? IS NULL OR region = ?)
              AND (? <> 'gmv' OR channel = 'wx_mini')
              AND (? <> 'net_pay_amount' OR category = '家电')
            GROUP BY 1, 2""",
            [month, month, region, region, metric, metric],
        ).fetchall()
    }


def metric_columns(sql, metric):
    fields = ("gmv", "order_amount") if metric == "gmv" else ("net_pay_amount", "pay_amount")
    return {
        select.alias_or_name.lower()
        for select in parse_one(sql, dialect="duckdb").expressions
        if select.alias_or_name and any(
            column.name.lower() in fields
            for aggregate in select.find_all(exp.Sum)
            for column in aggregate.find_all(exp.Column)
        )
    }


def replay(db, sql, metric, month, region, chart, expected):
    columns = metric_columns(sql, metric)
    cursor = db.execute(sql)
    names = [column[0].lower() for column in cursor.description]
    rows = cursor.fetchall()
    if month:
        period_names = {"order_month", "month", "period"}.intersection(names)
        if not period_names:
            return len(rows) == 1 and any(
                rows[0][names.index(name)] is not None
                and cents(rows[0][names.index(name)]) == expected[(month, "合计")]
                for name in columns.intersection(names)
            )
        monthly_gold = gold(db, metric, None, region, None)
        return any(
            len(month_values) == len(rows)
            and (month, "合计") in month_values
            and all(monthly_gold.get(key) == value for key, value in month_values.items())
            for name in columns.intersection(names)
            for period_name in sorted(period_names)
            for month_values in [{
                (str(row[names.index(period_name)]), "合计"): cents(row[names.index(name)])
                for row in rows if row[names.index(name)] is not None
            }]
        )
    if not chart:
        return False
    amount, period, dimension = (chart[key].lower() for key in ("metric", "period_column", "dimension"))
    if amount not in columns or not {amount, period, dimension}.issubset(names):
        return False
    actual = {}
    for row in rows:
        period_value = str(row[names.index(period)])
        if period_value in MONTHS:
            key = (period_value, str(row[names.index(dimension)]))
            actual[key] = actual.get(key, Decimal(0)) + Decimal(str(row[names.index(amount)]))
    return {key: cents(value) for key, value in actual.items()} == expected


def amount_present(text, amount):
    values = re.findall(r"(?<![\d.,])[-−+]?\s*\d[\d,]*\.\d{2}(?![\d.,])", text)
    return abs(amount) in {abs(cents(value.replace(",", "").replace("−", "-").replace(" ", ""))) for value in values}


def reporting_text(answer):
    answer = re.sub(r"```.*?```", "", answer, flags=re.S)
    return re.split(r"(?m)^\s*(?:#+\s*|\*\*)?(?:口径|数据依据|所用 SQL)", answer, maxsplit=1)[0]


def attribution_checks(chart, dimension, expected, answer):
    keys = {key for _, key in expected}
    baseline, current = (
        {key: expected.get((period, key), Decimal(0)) for key in keys} for period in MONTHS
    )
    deltas = {key: current[key] - baseline[key] for key in keys}
    total_base, total_current = sum(baseline.values()), sum(current.values())
    total_delta = total_current - total_base
    worst = min(deltas, key=deltas.get)
    labels = (worst, *CHANNEL_LABELS.get(worst, ()))
    chart_ok = bool(chart) and (
        chart["dimension"] == dimension
        and (chart["base_period"], chart["current_period"]) == MONTHS
        and tuple(cents(chart[key]) for key in ("total_base", "total_current", "total_delta"))
        == (total_base, total_current, total_delta)
        and len(chart["items"]) == len(keys)
        and {row["key"]: tuple(cents(row[key]) for key in ("base", "current", "delta"))
             for row in chart["items"]} == {key: (baseline[key], current[key], deltas[key]) for key in keys}
    )
    direction = "下降" if total_delta < 0 else "上升"
    total_reported = any(
        amount_present(segment, total_delta) and re.search(
            "下降|减少|下滑|净降|降幅|[-−]" if total_delta < 0 else "上升|增加|增长|[+]", segment
        )
        for segment in re.split(r"[\n。；]", answer)
    )
    worst_reported = any(
        any(label.lower() in segment.lower() for label in labels) and amount_present(segment, deltas[worst])
        for segment in re.split(r"[\n。；]", answer)
    )
    checks = {"贡献度图表": chart_ok, "回答净变化": total_reported, "回答最大拖累金额": worst_reported}
    return checks, f"合计{direction} {abs(total_delta):,.2f} 元，最大拖累 {worst}（{deltas[worst]:+,.2f} 元）"


def business_checks(expected, answer):
    text = re.sub(r"```.*?```", "", answer, flags=re.S).replace("**", "")
    segments = re.split(r"[\n。；！？]", text)
    declines = {
        key: expected.get((MONTHS[1], key), Decimal(0)) - amount
        for (period, key), amount in expected.items()
        if period == MONTHS[0] and expected.get((MONTHS[1], key), Decimal(0)) < amount
    }
    missing = []
    for key, delta in sorted(declines.items()):
        labels = (key, *CHANNEL_LABELS.get(key, ()))
        if not any(
            any(label.casefold() in segment.casefold() for label in labels)
            and amount_present(segment, delta)
            and re.search(r"下降|减少|下滑|下跌|拖累|[-−]\s*\d", segment)
            for segment in segments
        ):
            missing.append(f"{key}（{delta:+,.2f} 元）")
    contradicts = [segment.strip() for segment in segments if OTHER_CHANNELS_GROW.search(segment)]
    claims = []
    for segment in re.split(r"[\n。；！？]", text):
        if CAUSE_TOPIC.search(segment) and CAUSE_CLAIM.search(segment) and not UNCERTAIN.search(segment):
            claims.append(segment.strip())
    limitation = bool(LIMITATION.search(text))
    checks = {
        "下滑渠道均列出": not missing,
        "无渠道方向矛盾": not contradicts,
        "说明因果证据限制": limitation,
        "未发现无证据因果断言": not claims,
    }
    notes = [f"漏报：{item}" for item in missing]
    notes.extend(f"渠道方向矛盾：{item}" for item in contradicts)
    notes.extend(f"因果断言待复核：{item}" for item in claims)
    if not limitation:
        notes.append("未明确说明现有汇总数据不足以确认退款或其他业务原因。")
    return checks, notes


def assess_turn(db, app, result, audit_file, user, metric, turn):
    question, month, region, dimension = turn
    expected = gold(db, metric, month, region, dimension)
    answer = result.get("answer") or ""
    chart = result.get("chart")
    state = app.get_state({"configurable": {"thread_id": result["thread_id"]}}).values
    executed = []
    found_attribution = False
    for message in reversed(state.get("messages", [])):
        if isinstance(message, HumanMessage) and not message.content.startswith("口径确认："):
            break
        for call in reversed(getattr(message, "tool_calls", [])):
            if call["name"] == "execute_sql" and (not dimension or found_attribution):
                executed.append(call["args"]["sql"].strip())
            if call["name"] == "attribute_change" and not found_attribution:
                found_attribution = True
    audit = [json.loads(line) for line in audit_file.read_text().splitlines()] if audit_file.exists() else []
    sqls = {entry["raw_sql"].strip(): entry["rewritten_sql"] for entry in audit
            if entry["user_id"] == user and entry["status"] in {"allowed", "rewritten"}}
    candidates = [sqls[sql] for sql in executed if sql in sqls]
    replay_candidates = candidates[:1] if dimension else candidates
    checks = {
        "可读回答": result["status"] == "answer" and bool(answer.strip())
        and not re.search(r"DSML|未能生成可读结论", answer),
        "口径保留": state.get("pinned_metric") == metric,
        "实际执行 SQL 对金标": any(
            replay(db, sql, metric, month, region, chart, expected) for sql in replay_candidates
        ),
    }
    if month:
        amount = next(iter(expected.values()))
        checks["回答金额"] = amount_present(reporting_text(answer), amount)
        detail = f"{month}，{region or '全国'}，{amount:,.2f} 元"
    else:
        extra_checks, detail = attribution_checks(chart, dimension, expected, reporting_text(answer))
        checks.update(extra_checks)
    notes = []
    if dimension == "channel":
        business, notes = business_checks(expected, answer)
        checks.update(business)
    return checks, detail, candidates, answer or result.get("message") or result["status"], notes


def run_case(app, audit_file, name, metric, turns):
    user = f"live-eval-{name}"
    thread = None
    rows = []
    with duckdb.connect(str(ROOT / "data/warehouse.duckdb"), read_only=True) as db:
        for index, turn in enumerate(turns):
            case_id = f"{name}-{index + 1}"
            with trace_turn(case_id) as trace:
                result = ask(turn[0], "national_director", user, thread)
                same_thread = not thread or result["thread_id"] == thread
                thread = result["thread_id"]
                trace["session_id"] = thread
                clarification = result["status"] == "clarify"
                if name == "gmv" and index == 0 and clarification:
                    result = resume(thread, metric)
            checks, expected, sqls, answer, notes = assess_turn(db, app, result, audit_file, user, metric, turn)
            checks["会话连续"] = same_thread
            checks["澄清行为"] = clarification == (name == "gmv" and index == 0)
            rows.append((case_id, turn[0], checks, expected, sqls, answer,
                         trace["stats"]["total_ms"] / 1000, notes, trace))
    return rows


def render(rows, model):
    timestamp = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    lines = [
        "# 真实模型端到端评测", "",
        f"- 运行时间（北京时间）：{timestamp}",
        f"- 模型配置：{model}；全国总监角色；本地模拟电商数仓。",
        "- GMV 会话从口径澄清起步，随后同会话连续追问三轮。另用独立会话测实付净额渠道归因。",
        "- 金标由原始订单独立聚合。只读重放审计记录中由网关实际执行的查询，并核对金额、图表的期间和各分组金额。",
        "- 渠道归因另检查所有下降渠道及其金额、与明细矛盾的概括、因果证据限制和常见无证据因果措辞。文字规则只覆盖固定样本，需结合原答复核。",
        "- 每一行的所有检查通过才算该轮通过。真实模型采样结果可能波动。", "",
        f"合计 **{sum(all(row[2].values()) for row in rows)}/{len(rows)}** 轮通过。", "",
        "| 轮次 | 结果 | 耗时 | 金标 | 失败检查 |",
        "| --- | --- | ---: | --- | --- |",
    ]
    for name, _, checks, expected, _, _, seconds, _, _ in rows:
        failed = "、".join(key for key, passed in checks.items() if not passed)
        lines.append(f"| {name} | {'通过' if not failed else '失败'} | {seconds:.1f} s | {expected} | {failed or '—'} |")
    lines += ["", "## Trace 可观测验收", "",
              "总耗时包含同轮口径恢复，不含评分与 OTLP 上传。SQL 耗时为网关记录的数据库执行和取行耗时；调用并行时为累计值。Token 来自模型返回，缺失时记为未测到。",
              "", "| 轮次 | 总耗时 ms | 模型 ms / 次 | Token 入 / 出 / 总 | SQL ms / 次 | 贡献度回退 | 上传 | Trace ID |",
              "| --- | ---: | ---: | ---: | ---: | --- | --- | --- |"]
    for *_, trace in rows:
        stats = trace["stats"]
        tokens = stats["tokens"]
        usage = " / ".join(str(tokens[key]) for key in ("input", "output", "total")) if tokens is not None else "未测到"
        lines.append(
            f"| {trace['name']} | {stats['total_ms']:.1f} | {stats['model_ms']:.1f} / {stats['model_calls']} "
            f"| {usage} | {stats['sql_ms']:.1f} / {stats['sql_calls']} "
            f"| {'是' if stats['fallback'] else '否'} | {trace['export']} | `{trace['id']}` |"
        )
    slow = max((row[-1] for row in rows), key=lambda trace: trace["stats"]["total_ms"])
    slow_stats = slow["stats"]
    model_spans = [span for span in slow["spans"] if span["name"] == "model"]
    if model_spans:
        longest = max(model_spans, key=lambda span: span["end_ns"] - span["start_ns"])
        lines += ["", f"最慢轮次 `{slow['name']}`：总计 {slow_stats['total_ms']:.1f} ms，"
                  f"模型累计 {slow_stats['model_ms']:.1f} ms，SQL 累计 {slow_stats['sql_ms']:.1f} ms。"
                  f"最慢模型 span 为第 {longest['metadata']['step']} 步"
                  f"（{(longest['end_ns'] - longest['start_ns']) / 1_000_000:.1f} ms，`{longest['id']}`）。"]
    for name, question, _, _, sqls, answer, _, notes, _ in rows:
        lines += ["", f"## {name}", "", question, ""]
        if notes:
            lines += ["业务结论检查", "", *[f"- {note}" for note in notes], ""]
        lines += ["实际执行 SQL（本轮候选）", ""]
        for sql in dict.fromkeys(sqls):
            lines += ["\x60\x60\x60sql", sql, "\x60\x60\x60"]
        lines += ["", "回答", "", answer]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "eval/reports/live.md")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    os.environ["DUCKDB_PATH"] = str(ROOT / "data/warehouse.duckdb")
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
    app = get_graph()
    with tempfile.TemporaryDirectory(prefix="data-agent-live-") as temp:
        audit_file = Path(temp) / "audit.jsonl"
        os.environ["DATA_AGENT_AUDIT_PATH"] = str(audit_file)
        with ThreadPoolExecutor(max_workers=2) as executor:
            gmv = executor.submit(run_case, app, audit_file, "gmv", "gmv", GMV_TURNS)
            net = executor.submit(run_case, app, audit_file, "net", "net_pay_amount", (NET_TURN,))
            rows = gmv.result() + net.result()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render(rows, model), encoding="utf-8")
    for name, _, checks, expected, _, _, seconds, notes, trace in rows:
        print(f"{name}: {checks} ({seconds:.1f}s) {expected}")
        print(f"  trace={trace['id']} export={trace['export']} {trace['stats']}")
        for note in notes:
            print(f"  {note}")
    print(args.output)
    return 0 if all(all(row[2].values()) for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
