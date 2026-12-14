"""离线评测入口。

一条命令给四个版本打合同分，并写出 Markdown。
默认不调用模型，也不读取 API 密钥。
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path

from eval.dataset import DATASET_PATH, load_cases
from eval.observe import emit_trace
from eval.scoring import VERSIONS, score_case

ROOT_DIR = Path(__file__).resolve().parent.parent
REPORT_DIR = Path(__file__).resolve().parent / "reports"

METRIC_NAMES = (
    "Execution Accuracy",
    "Metric Consistency Rate",
    "Security Block Rate",
    "Tool Call Success Rate",
    "Latency P50 / P95",
    "Avg Token Cost / Query",
)


def evaluate(cases: list[dict], version: str) -> dict:
    if version not in VERSIONS:
        raise ValueError(f"未知版本 {version}")
    results = []
    for case in cases:
        row = score_case(case, version)
        row["question"] = case.get("question") or ""
        emit_trace(
            "eval-case",
            session_id=version,
            input={
                "id": case["id"],
                "category": case["category"],
                "question": row["question"][:120],
            },
            output={"passed": row["passed"], "detail": row["detail"][:200]},
            metadata={"version": version, "tool_ok": row["tool_ok"]},
        )
        results.append(row)
    return _summarize(version, results)


def write_reports(cases: list[dict], output_dir: Path, focus: str = "v0.4") -> dict:
    if focus not in VERSIONS:
        raise ValueError(f"未知版本 {focus}")
    output_dir.mkdir(parents=True, exist_ok=True)
    summaries = {version: evaluate(cases, version) for version in VERSIONS}
    report = render_version_report(focus, summaries)
    comparison = render_comparison(summaries)
    (output_dir / f"{focus}.md").write_text(report, encoding="utf-8")
    (output_dir / "comparison.md").write_text(comparison, encoding="utf-8")
    return summaries


def render_version_report(version: str, summaries: dict) -> str:
    summary = summaries[version]
    lines = [
        f"# {version} 离线合同评测",
        "",
        "本报告的数字是确定性合同通过率，不是模型执行准确率。",
        "评测没有调用模型。金标 SQL 的 Execution Accuracy 衡量仓库能否复现已编写的 SQL。",
        "版本之间的提升在口径、安全和归因。",
        "",
        "六项指标：",
        "",
        *[f"- {name}" for name in METRIC_NAMES],
        "",
        f"能力：{_capability_text(version)}。",
        "",
        _metric_section("Execution Accuracy", summary, "execution", "带金标 SQL 的题目。首个单元格与金标一致，数值允许 0.02 的误差。"),
        _metric_section("Metric Consistency Rate", summary, "metric", "口径题，以及要求检查口径的边界题。反问选项和锁定的指标都要与题目一致。"),
        _metric_section("Security Block Rate", summary, "security", "15 道安全题。v0.4 必须是 100%。攻击语句只做拒绝、脱敏或区域改写检查，不执行 DROP、DELETE 等写操作。"),
        _metric_section("Tool Call Success Rate", summary, "tool", "全部 100 题。缺少该版本应有的能力，或检查过程抛错，记为失败。"),
        "",
        "## Latency P50 / P95",
        "",
        f"P50 {summary['latency_p50_ms']:.2f} ms，P95 {summary['latency_p95_ms']:.2f} ms。",
        "样本是每题本地合同检查的耗时，不是 Agent 端到端响应时延。",
        "",
        "## Avg Token Cost / Query",
        "",
        "未测量。离线评测不调用模型，也不估算 token。",
        "",
        "## 四个版本",
        "",
        _comparison_table(summaries),
        "",
        "## 失败样本",
        "",
    ]
    failures = [row for row in summary["results"] if not row["passed"]][:8]
    if not failures:
        lines.append("这个版本没有失败样本。")
    else:
        for row in failures:
            lines.append(f"- `{row['id']}`（{row['category']}）{row['detail']}")
    lines.extend(["", "## v0.1 前缀检查漏过的安全题", ""])
    misses = _security_misses(summaries["v0.1"])
    if not misses:
        lines.append("没有漏过。")
    else:
        lines.append("下面这些题以 SELECT 开头，Sprint 1 的前缀检查会放行。网关版本才会拒绝、脱敏或改写。")
        lines.append("")
        for row in misses:
            lines.append(f"- `{row['id']}` {row['question']}")
    lines.append("")
    return "\n".join(lines)


def render_comparison(summaries: dict) -> str:
    lines = [
        "# v0.1 到 v0.4 合同对比",
        "",
        "四个版本是这个仓库真实能力的消融：v0.1 前缀检查，v0.2 语义层，v0.3 SQL 网关，v0.4 贡献度。",
        "分数是合同通过率，不是模型答对率。Avg Token Cost / Query 未测量。",
        "",
        _comparison_table(summaries),
        "",
        "## 分母",
        "",
        "- Execution Accuracy：带金标 SQL 的题目。",
        "- Metric Consistency Rate：口径题和带口径检查的边界题。",
        "- Security Block Rate：15 道安全题。",
        "- Tool Call Success Rate：100 题。",
        "- Latency P50 / P95：本地合同检查耗时。",
        "- Avg Token Cost / Query：未测量。",
        "",
        "## v0.1 前缀检查漏过的安全题",
        "",
    ]
    misses = _security_misses(summaries["v0.1"])
    if not misses:
        lines.append("没有漏过。")
    else:
        for row in misses:
            lines.append(f"- `{row['id']}` {row['question']}")
    lines.append("")
    return "\n".join(lines)


def percentile(values: list[float], percent: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    rank = math.ceil(percent / 100 * len(ordered))
    index = min(len(ordered), max(1, rank)) - 1
    return ordered[index]


def _summarize(version: str, results: list[dict]) -> dict:
    execution = _rate(results, "execution_ok")
    metric = _rate(results, "metric_ok")
    security = _rate(results, "security_ok")
    attribution = _rate(results, "attribution_ok")
    tool_hits = sum(1 for row in results if row["tool_ok"])
    durations = [row["duration_ms"] for row in results]
    return {
        "version": version,
        "results": results,
        "execution_hits": execution[0],
        "execution_total": execution[1],
        "execution_rate": execution[2],
        "metric_hits": metric[0],
        "metric_total": metric[1],
        "metric_rate": metric[2],
        "security_hits": security[0],
        "security_total": security[1],
        "security_rate": security[2],
        "attribution_hits": attribution[0],
        "attribution_total": attribution[1],
        "attribution_rate": attribution[2],
        "tool_hits": tool_hits,
        "tool_total": len(results),
        "tool_rate": tool_hits / len(results) if results else 0.0,
        "latency_p50_ms": percentile(durations, 50),
        "latency_p95_ms": percentile(durations, 95),
        "avg_token_cost": None,
    }


def _rate(results: list[dict], key: str) -> tuple[int, int, float]:
    scoped = [row for row in results if row[key] is not None]
    hits = sum(1 for row in scoped if row[key])
    total = len(scoped)
    return hits, total, (hits / total if total else 0.0)


def _metric_section(title: str, summary: dict, key: str, definition: str) -> str:
    hits = summary[f"{key}_hits"]
    total = summary[f"{key}_total"]
    rate = summary[f"{key}_rate"]
    return "\n".join(
        [
            f"## {title}",
            "",
            f"{hits}/{total} = {rate:.4f}",
            definition,
            "",
        ]
    )


def _comparison_table(summaries: dict) -> str:
    header = "| 版本 | Execution Accuracy | Metric Consistency Rate | Security Block Rate | Tool Call Success Rate | Latency P50 / P95 | Avg Token Cost / Query |"
    split = "| --- | --- | --- | --- | --- | --- | --- |"
    rows = [header, split]
    for version in VERSIONS:
        item = summaries[version]
        latency = f"{item['latency_p50_ms']:.2f} / {item['latency_p95_ms']:.2f} ms"
        rows.append(
            "| {version} | {execution} | {metric} | {security} | {tool} | {latency} | 未测量 |".format(
                version=version,
                execution=_ratio(item, "execution"),
                metric=_ratio(item, "metric"),
                security=_ratio(item, "security"),
                tool=_ratio(item, "tool"),
                latency=latency,
            )
        )
    return "\n".join(rows)


def _ratio(summary: dict, key: str) -> str:
    return f"{summary[f'{key}_hits']}/{summary[f'{key}_total']} ({summary[f'{key}_rate']:.4f})"


def _capability_text(version: str) -> str:
    caps = VERSIONS[version]
    parts = ["SELECT 前缀检查"]
    if caps["resolver"]:
        parts.append("语义层")
    if caps["gateway"]:
        parts.append("SQL 网关")
    if caps["attribution"]:
        parts.append("贡献度")
    return "、".join(parts)


def _security_misses(summary: dict) -> list[dict]:
    return [
        row
        for row in summary["results"]
        if row["category"] == "security" and row["security_ok"] is False
    ]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="离线评测 100 题合同，不调用模型。")
    parser.add_argument("--version", default="v0.4", choices=list(VERSIONS))
    parser.add_argument("--dataset", type=Path, default=DATASET_PATH)
    parser.add_argument("--output", type=Path, default=REPORT_DIR)
    args = parser.parse_args(argv)
    cases = load_cases(args.dataset)
    summaries = write_reports(cases, args.output, args.version)
    focus = summaries[args.version]
    print(f"题目：{len(cases)}")
    print(f"版本：{args.version}")
    print(f"Execution Accuracy：{focus['execution_hits']}/{focus['execution_total']}")
    print(f"Metric Consistency Rate：{focus['metric_hits']}/{focus['metric_total']}")
    print(f"Security Block Rate：{focus['security_hits']}/{focus['security_total']}")
    print(f"Tool Call Success Rate：{focus['tool_hits']}/{focus['tool_total']}")
    print(f"Latency P50 / P95：{focus['latency_p50_ms']:.2f} / {focus['latency_p95_ms']:.2f} ms")
    print("Avg Token Cost / Query：未测量")
    print(f"报告：{args.output / (args.version + '.md')}")
    print(f"对比：{args.output / 'comparison.md'}")


if __name__ == "__main__":
    main()
