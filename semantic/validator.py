"""启动与 CI 语义一致性校验：
确保 ontology.yaml、metrics.yaml、policies.yaml 之间的表名、字段与指标完全对齐。
"""

from __future__ import annotations

from security.sql_gateway import load_policy
from semantic.ontology import load_ontology
from semantic.resolver import load_catalog

ALLOWED_ACTION_MODES = {"human_approval_required"}


def validate_semantic_consistency() -> list[str]:
    """返回错误列表；空列表表示全部一致。"""
    errors: list[str] = []
    ont = load_ontology()
    catalog = load_catalog()
    policy = load_policy()
    policy_tables: dict[str, dict] = policy.get("tables") or {}

    # 1. 对象映射的物理表必须在 policies.yaml 中注册
    for obj in ont.objects.values():
        if obj.backing_table not in policy_tables:
            errors.append(f"对象 {obj.name} 的物理表 `{obj.backing_table}` 未在 policies.yaml 中注册。")

    # 2. SalesSnapshot 声明的指标必须与 metrics.yaml 一致
    sales_obj = ont.objects.get("SalesSnapshot")
    if sales_obj is None:
        errors.append("本体缺少核心对象 `SalesSnapshot`。")
    else:
        ont_metrics = set(sales_obj.metrics)
        cat_metrics = set(catalog.metrics.keys())
        if ont_metrics != cat_metrics:
            errors.append(
                f"SalesSnapshot 指标 {sorted(ont_metrics)} 与 metrics.yaml {sorted(cat_metrics)} 不一致。"
            )

    # 3. 每条 Link 的 join_keys 必须同时存在于 source/target 对应物理表的列清单中
    for link in ont.links:
        src = ont.objects.get(link.source)
        tgt = ont.objects.get(link.target)
        if src is None or tgt is None:
            errors.append(f"关系 `{link.name}` 引用了未定义对象：{link.source} -> {link.target}。")
            continue
        src_cols = set((policy_tables.get(src.backing_table) or {}).get("columns") or [])
        tgt_cols = set((policy_tables.get(tgt.backing_table) or {}).get("columns") or [])
        for key in link.join_keys:
            if key not in src_cols:
                errors.append(f"关系 `{link.name}` 的连接键 `{key}` 不在 {src.backing_table} 中。")
            if key not in tgt_cols:
                errors.append(f"关系 `{link.name}` 的连接键 `{key}` 不在 {tgt.backing_table} 中。")

    # 4. Action 必须绑定已注册对象，且执行模式在安全白名单内
    for act in ont.actions:
        target_obj = act.get("target_object")
        if target_obj not in ont.objects:
            errors.append(f"Action `{act.get('name')}` 绑定了未定义对象 `{target_obj}`。")
        mode = act.get("execution_mode")
        if mode not in ALLOWED_ACTION_MODES:
            errors.append(f"Action `{act.get('name')}` 的执行模式 `{mode}` 不在白名单 {sorted(ALLOWED_ACTION_MODES)} 内。")

    return errors


def assert_semantic_consistency() -> None:
    errors = validate_semantic_consistency()
    if errors:
        raise ValueError("语义层与本体一致性校验失败：\n- " + "\n- ".join(errors))
