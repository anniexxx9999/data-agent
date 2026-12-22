"""轻量业务本体加载与图关系查询。

定位：在 metrics.yaml（指标口径层）之上补充 Objects / Links / Diagnostic Rules / Actions，
用于跨表关联路径推理与结构化归因引导。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

ONTOLOGY_PATH = Path(__file__).resolve().parent / "ontology.yaml"


@dataclass(frozen=True)
class BusinessObject:
    name: str
    label: str
    backing_table: str
    primary_key: tuple[str, ...]
    grain: str
    description: str
    metrics: tuple[str, ...] = ()
    sensitive_properties: tuple[str, ...] = ()


@dataclass(frozen=True)
class ObjectLink:
    name: str
    source: str
    target: str
    cardinality: str
    join_keys: tuple[str, ...]
    rule: str


@dataclass(frozen=True)
class Ontology:
    objects: dict[str, BusinessObject]
    links: tuple[ObjectLink, ...]
    diagnostic_rules: tuple[dict, ...]
    actions: tuple[dict, ...]

    def find_join_path(self, source: str, target: str) -> list[ObjectLink] | None:
        """在对象关系图上用 BFS 查找从 source 到 target 的最短关联路径（无向遍历）。"""
        if source not in self.objects or target not in self.objects:
            return None
        if source == target:
            return []

        adj: dict[str, list[tuple[str, ObjectLink]]] = {k: [] for k in self.objects}
        for link in self.links:
            adj[link.source].append((link.target, link))
            adj[link.target].append((link.source, link))

        visited = {source}
        queue: deque[tuple[str, list[ObjectLink]]] = deque([(source, [])])

        while queue:
            cur, path = queue.popleft()
            for nxt, link in adj[cur]:
                if nxt in visited:
                    continue
                new_path = [*path, link]
                if nxt == target:
                    return new_path
                visited.add(nxt)
                queue.append((nxt, new_path))
        return None

    def get_diagnostic_plan(self, metric_name: str) -> dict | None:
        """按目标指标返回本体中定义的跨对象排查链路与防误判约束。"""
        for rule in self.diagnostic_rules:
            if rule.get("target_metric") == metric_name:
                return rule
        return None

    def render_summary(self) -> str:
        """生成适合注入 Prompt 或文档展示的精简本体摘要。"""
        lines = ["## 业务本体概览（Objects / Links / Actions）", "### 对象"]
        for obj in self.objects.values():
            lines.append(f"- {obj.name}（{obj.label}）-> 表 `{obj.backing_table}`，粒度：{obj.grain}")
        lines.append("### 关系")
        for link in self.links:
            keys = ", ".join(link.join_keys)
            lines.append(f"- {link.source} --[{link.name} | keys: {keys}]--> {link.target}")
        lines.append("### 动作声明（仅审批草稿）")
        for act in self.actions:
            lines.append(f"- {act['name']}（{act['label']}，模式：{act['execution_mode']}）")
        return "\n".join(lines)


@lru_cache(maxsize=1)
def load_ontology(path: Path = ONTOLOGY_PATH) -> Ontology:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    objects = {
        item["name"]: BusinessObject(
            name=item["name"],
            label=item["label"],
            backing_table=item["backing_table"],
            primary_key=tuple(item.get("primary_key") or []),
            grain=item["grain"],
            description=item["description"],
            metrics=tuple(item.get("metrics") or []),
            sensitive_properties=tuple(item.get("sensitive_properties") or []),
        )
        for item in raw["objects"]
    }
    links = tuple(
        ObjectLink(
            name=item["name"],
            source=item["source"],
            target=item["target"],
            cardinality=item["cardinality"],
            join_keys=tuple(item.get("join_keys") or []),
            rule=item["rule"],
        )
        for item in raw.get("links") or []
    )
    return Ontology(
        objects=objects,
        links=links,
        diagnostic_rules=tuple(raw.get("diagnostic_rules") or []),
        actions=tuple(raw.get("actions") or []),
    )
