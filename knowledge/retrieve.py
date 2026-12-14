"""历史 SQL 检索。

这里故意不用向量库。例子只有几条时，词面重合更可解释。
调用方还要传入维度家族，用来丢掉槽位冲突的例子，避免把「华东」的过滤条件套到「华南」上。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

MEMORY_PATH = Path(__file__).resolve().parent / "sql_memory.json"
MIN_SHARED_TAGS = 3


@lru_cache(maxsize=1)
def _load_entries() -> tuple[dict, ...]:
    data = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
    return tuple(data)


def retrieve_examples(
    tokens: set[str],
    metric: str | None,
    families: list[set[str]],
    limit: int = 2,
) -> list[dict]:
    """返回与当前问题和已锁定指标相容的历史 SQL。"""
    if not metric:
        return []

    scored: list[tuple[float, dict]] = []
    for entry in _load_entries():
        if entry.get("metric") != metric:
            continue
        tags = set(entry.get("tags") or [])
        if _has_slot_conflict(tokens, tags, families):
            continue
        shared = tokens & tags
        if len(shared) < MIN_SHARED_TAGS:
            continue
        score = len(shared) / len(tokens | tags)
        scored.append((score, entry))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in scored[:limit]]


def render_examples(entries: list[dict]) -> str:
    if not entries:
        return ""
    lines = [
        "## 历史已验证 SQL",
        "只参考表、过滤字段和聚合写法。月份、区域、品类、渠道必须按本问题重写。",
        "结果数字只能来自本次 execute_sql，不能从记忆里抄。",
    ]
    for entry in entries:
        lines.append(f"参考问题：{entry['question']}\n```sql\n{entry['sql']}\n```")
    return "\n".join(lines)


def _has_slot_conflict(tokens: set[str], tags: set[str], families: list[set[str]]) -> bool:
    for family in families:
        question_values = tokens & family
        example_values = tags & family
        if question_values and example_values and not (question_values & example_values):
            return True
    return False
