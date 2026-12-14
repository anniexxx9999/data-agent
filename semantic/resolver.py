"""把自然语言问题绑定到语义层。

模型可以写 SQL，但不能决定「销售额」是哪一个口径。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

from knowledge.retrieve import render_examples, retrieve_examples

CATALOG_PATH = Path(__file__).resolve().parent / "metrics.yaml"
ANALYSIS_WORDS = ("渠道", "区域", "品类", "下滑", "拆解", "对比", "退款", "订单")
DIAGNOSTIC_WORDS = ("下滑", "退款", "为什么", "原因")


@dataclass(frozen=True)
class Metric:
    name: str
    label: str
    model: str
    expr: str
    description: str
    synonyms: tuple[str, ...]

    def terms(self) -> tuple[str, ...]:
        return (self.name, self.label, *self.synonyms)


@dataclass(frozen=True)
class Catalog:
    models: dict[str, dict]
    metrics: dict[str, Metric]
    dimensions: tuple[dict, ...]
    ambiguity_groups: tuple[dict, ...]

    def families(self) -> list[set[str]]:
        families: list[set[str]] = []
        for dim in self.dimensions:
            values = set(dim.get("values") or [])
            values.update((dim.get("value_labels") or {}).values())
            if len(values) >= 2:
                families.append(values)
        return families


@dataclass(frozen=True)
class ResolveResult:
    needs_clarification: bool
    pinned_metric: str | None
    clarify_question: str
    clarify_options: list[dict]
    semantic_brief: str
    sql_examples: str


@lru_cache(maxsize=1)
def load_catalog() -> Catalog:
    raw = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))
    metrics = {
        item["name"]: Metric(
            name=item["name"],
            label=item["label"],
            model=item["model"],
            expr=item["expr"],
            description=item["description"],
            synonyms=tuple(item.get("synonyms") or []),
        )
        for item in raw["metrics"]
    }
    models = {item["name"]: item for item in raw["models"]}
    return Catalog(
        models=models,
        metrics=metrics,
        dimensions=tuple(raw.get("dimensions") or []),
        ambiguity_groups=tuple(raw.get("ambiguity_groups") or []),
    )


def resolve_question(question: str, preset: str | None = None) -> ResolveResult:
    catalog = load_catalog()
    pinned = canonicalize(preset, _all_options(catalog)) if preset else None
    group = _matched_group(question, catalog)
    mentioned = _mentioned_metrics(question, catalog)

    needs = False
    clarify_question = ""
    options: list[dict] = []
    selected: list[str] = []

    if pinned:
        selected = [pinned]
    elif group is not None:
        in_group = [name for name in mentioned if name in group["candidates"]]
        if len(in_group) == 1:
            pinned = in_group[0]
            selected = [pinned]
        else:
            needs = True
            clarify_question = group["question"]
            options = [_option(catalog.metrics[name]) for name in group["candidates"]]
    elif len(mentioned) == 1:
        pinned = mentioned[0]
        selected = [pinned]
    else:
        selected = mentioned

    brief = "" if needs else render_brief(catalog, question, selected)
    examples = ""
    if pinned and not needs:
        examples = render_examples(
            retrieve_examples(
                extract_tokens(question, catalog),
                metric=pinned,
                families=catalog.families(),
            )
        )
    return ResolveResult(
        needs_clarification=needs,
        pinned_metric=pinned,
        clarify_question=clarify_question,
        clarify_options=options,
        semantic_brief=brief,
        sql_examples=examples,
    )


def canonicalize(choice: object, options: list[dict]) -> str | None:
    """把用户回复收成唯一的指标 id。回复同时沾到两个口径时返回 None。"""
    text = str(choice or "").strip()
    if not text:
        return None
    if text.isdigit():
        index = int(text) - 1
        if 0 <= index < len(options):
            return options[index]["id"]
        return None

    folded = text.casefold()
    hits: list[str] = []
    for option in options:
        terms = [option["id"], option["label"], *option.get("synonyms", [])]
        if any(term and term.casefold() in folded for term in terms):
            hits.append(option["id"])
    unique = list(dict.fromkeys(hits))
    if len(unique) == 1:
        return unique[0]
    return None


def extract_tokens(question: str, catalog: Catalog | None = None) -> set[str]:
    catalog = catalog or load_catalog()
    tokens: set[str] = set()
    for metric in catalog.metrics.values():
        if any(_contains(question, term) for term in metric.terms()):
            tokens.add(metric.name)
            tokens.add(metric.label)
    for group in catalog.ambiguity_groups:
        for trigger in group["triggers"]:
            if _contains(question, trigger):
                tokens.add(trigger)
    for dim in catalog.dimensions:
        for value in dim.get("values") or []:
            if _contains(question, value):
                tokens.add(value)
        labels = dim.get("value_labels") or {}
        for label, code in _matched_labels(question, labels):
            tokens.add(label)
            tokens.add(str(code))
    for match in re.finditer(r"(20\d{2})年(\d{1,2})月", question):
        tokens.add(f"{match.group(1)}-{int(match.group(2)):02d}")
    for word in ANALYSIS_WORDS:
        if word in question:
            tokens.add(word)
    return tokens


def render_brief(catalog: Catalog, question: str, metric_names: list[str]) -> str:
    lines = ["## 语义层约束"]
    if not metric_names:
        lines.append("没有锁定单一指标。先查表结构，不要把中文业务词直接当成字段名。")
    for name in metric_names:
        metric = catalog.metrics[name]
        table = catalog.models[metric.model]["table"]
        lines.append(
            f"指标 {metric.label}（{metric.name}）\n"
            f"表达式：{metric.expr}\n"
            f"表：{table}。{catalog.models[metric.model]['description']}\n"
            f"说明：{metric.description}"
        )
    for group in catalog.ambiguity_groups:
        if len(metric_names) == 1 and metric_names[0] in group["candidates"]:
            other_name = next(name for name in group["candidates"] if name != metric_names[0])
            other = catalog.metrics[other_name]
            lines.append(f"不要改用 {other.label}（{other.expr}），除非用户明确改口。")

    hints = _channel_hints(question, catalog)
    if hints:
        lines.append("渠道映射如下。写进 SQL 之前，仍要用 sample_column_values 核对，语义层可能过期：")
        lines.extend(f"- {label} → {code}" for label, code in hints)
    else:
        lines.append("复用会话已核实的渠道值；渠道值未知时用 sample_column_values。")

    if metric_names:
        for dimension in catalog.dimensions:
            if dimension["name"] in {"region", "category"} and dimension.get("values"):
                lines.append(f"{dimension['name']} 固定枚举：{'、'.join(dimension['values'])}。")

    if any(word in question for word in DIAGNOSTIC_WORDS):
        for name in ("order_cnt", "refund_rate"):
            metric = catalog.metrics[name]
            if name in metric_names:
                continue
            lines.append(f"诊断指标 {metric.label}：{metric.expr}。{metric.description}")
    return "\n".join(lines)


def latest_human_text(messages: list) -> str:
    for message in reversed(messages or []):
        if getattr(message, "type", None) != "human":
            continue
        content = getattr(message, "content", "")
        if isinstance(content, str):
            return content
    return ""


def _matched_group(question: str, catalog: Catalog) -> dict | None:
    for group in catalog.ambiguity_groups:
        if any(_contains(question, trigger) for trigger in group["triggers"]):
            return group
    return None


def _mentioned_metrics(question: str, catalog: Catalog) -> list[str]:
    found: list[str] = []
    for metric in catalog.metrics.values():
        if any(_contains(question, term) for term in metric.terms()):
            found.append(metric.name)
    return found


def _all_options(catalog: Catalog) -> list[dict]:
    return [_option(metric) for metric in catalog.metrics.values()]


def _option(metric: Metric) -> dict:
    return {
        "id": metric.name,
        "label": metric.label,
        "expr": metric.expr,
        "note": metric.description,
        "synonyms": list(metric.synonyms),
    }


def _channel_hints(question: str, catalog: Catalog) -> list[tuple[str, str]]:
    hints: list[tuple[str, str]] = []
    for dim in catalog.dimensions:
        if dim.get("name") != "channel":
            continue
        for label, code in _matched_labels(question, dim.get("value_labels") or {}):
            hints.append((label, str(code)))
    return hints


def _matched_labels(question: str, labels: dict) -> list[tuple[str, str]]:
    """长名称优先。问句里已有「微信小程序」时，不再单独记「小程序」。"""
    matched: list[tuple[str, str]] = []
    for label in sorted(labels, key=len, reverse=True):
        if not _contains(question, label):
            continue
        if any(_contains(longer, label) for longer, _code in matched):
            continue
        matched.append((label, labels[label]))
    return matched


def _contains(text: str, term: str) -> bool:
    if not text or not term:
        return False
    return term.casefold() in text.casefold()
