"""受控 Action 规则引擎：
1. 只读后端 EvidenceSnapshot 判定前置条件，不采信 LLM 自由文本。
2. 角色范围二次校验，继承 policies.yaml 行级过滤边界。
3. 幂等防重 + 人工确认后执行 + 全流程审计。
"""

from __future__ import annotations

import hashlib
import os
import uuid

from actions.adapters import ActionAdapter, MockTicketAdapter
from actions.models import ActionDraft, ActionStatus
from actions.store import ActionStore
from agent.frames import EvidenceSnapshot
from security.sql_gateway import load_policy, resolve_role
from semantic.ontology import load_ontology

REFUND_RATE_DELTA_THRESHOLD = 0.10


class ActionPermissionError(PermissionError):
    pass


class ActionNotFoundError(LookupError):
    pass


class ActionStateError(ValueError):
    pass


def actions_enabled() -> bool:
    return os.getenv("ENABLE_ONTOLOGY_ACTIONS", "true").strip().lower() not in {"0", "false", "no", "off"}


def _idempotency_key(session_id: str, action_name: str, target_slice: dict[str, str]) -> str:
    raw = "|".join(
        [
            session_id,
            action_name,
            target_slice.get("order_month", ""),
            target_slice.get("region", ""),
            target_slice.get("category", ""),
            target_slice.get("channel", ""),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _check_role_scope(role_id: str, target_slice: dict[str, str]) -> None:
    resolved = resolve_role(role_id)
    if resolved is None:
        raise ActionPermissionError(f"未知角色：{role_id}")
    policy = load_policy()
    role_spec = policy["roles"][resolved]
    for row_filter in role_spec.get("row_filters") or []:
        col = row_filter["column"]
        allowed_val = str(row_filter["value"])
        actual_val = target_slice.get(col)
        if actual_val and actual_val != allowed_val:
            raise ActionPermissionError(
                f"当前角色 `{resolved}` 仅允许操作 {col}={allowed_val}，无权对 {col}={actual_val} 发起或确认动作。"
            )


def evaluate_and_create_draft(
    snapshot: EvidenceSnapshot,
    store: ActionStore | None = None,
) -> ActionDraft | None:
    """基于真实查询证据快照评估是否触发 Action，满足条件则生成待审批草稿（幂等）。"""
    if not actions_enabled():
        return None
    if snapshot.order_check_status != "ok":
        return None
    if snapshot.net_pay_delta >= 0:
        return None
    if snapshot.refund_rate_delta is None or snapshot.refund_rate_delta < REFUND_RATE_DELTA_THRESHOLD:
        return None

    role_id = resolve_role(snapshot.role)
    if role_id is None:
        return None
    _check_role_scope(role_id, snapshot.target_slice)

    ont = load_ontology()
    action_spec = next(
        (a for a in ont.actions if a.get("name") == "open_refund_investigation"),
        None,
    )
    if action_spec is None:
        return None

    active_store = store or ActionStore()
    key = _idempotency_key(snapshot.session_id, action_spec["name"], snapshot.target_slice)
    existing = active_store.get_by_idempotency_key(key)
    if existing is not None:
        return existing

    draft = ActionDraft(
        draft_id=f"act_{uuid.uuid4().hex[:10]}",
        idempotency_key=key,
        session_id=snapshot.session_id,
        user_id=snapshot.user_id,
        role=role_id,
        action_name=action_spec["name"],
        label=action_spec["label"],
        execution_mode=action_spec["execution_mode"],
        status=ActionStatus.PENDING_APPROVAL.value,
        target_slice=dict(snapshot.target_slice),
        evidence={
            "net_pay_delta": round(snapshot.net_pay_delta, 2),
            "refund_rate_base": None if snapshot.refund_rate_base is None else round(snapshot.refund_rate_base, 4),
            "refund_rate_current": None if snapshot.refund_rate_current is None else round(snapshot.refund_rate_current, 4),
            "refund_rate_delta": round(snapshot.refund_rate_delta, 4),
            "repeat_rate_base": None if snapshot.repeat_rate_base is None else round(snapshot.repeat_rate_base, 4),
            "repeat_rate_current": None if snapshot.repeat_rate_current is None else round(snapshot.repeat_rate_current, 4),
        },
        sql_queries=list(snapshot.sql_queries),
    )
    active_store.save(draft)
    active_store.append_audit("draft_created", draft, snapshot.user_id, role_id)
    return draft


def get_action_draft(draft_id: str, store: ActionStore | None = None) -> ActionDraft:
    active_store = store or ActionStore()
    draft = active_store.get_by_id(draft_id)
    if draft is None:
        raise ActionNotFoundError(f"未找到 Action 草稿：{draft_id}")
    return draft


def confirm_action(
    draft_id: str,
    user_id: str,
    role: str,
    note: str = "",
    store: ActionStore | None = None,
    adapter: ActionAdapter | None = None,
) -> ActionDraft:
    active_store = store or ActionStore()
    draft = get_action_draft(draft_id, active_store)
    role_id = resolve_role(role)
    if role_id is None:
        raise ActionPermissionError(f"未知角色：{role}")
    _check_role_scope(role_id, draft.target_slice)
    if draft.role != role_id and role_id != "national_director":
        raise ActionPermissionError(f"角色 `{role_id}` 无权确认由 `{draft.role}` 创建的草稿。")

    # 幂等：已执行过直接返回既有回执，不重复调用外部适配器
    if draft.status == ActionStatus.EXECUTED.value:
        return draft
    if draft.status == ActionStatus.REJECTED.value:
        raise ActionStateError("该草稿已被驳回，无法再次确认。")

    draft.status = ActionStatus.EXECUTING.value
    draft.operator_note = (note or "").strip()[:200]
    active_store.save(draft)

    executor = adapter or MockTicketAdapter()
    try:
        ticket_id = executor.execute(draft, note=draft.operator_note)
    except Exception as exc:
        draft.status = ActionStatus.FAILED.value
        draft.error_message = str(exc)[:300]
        active_store.save(draft)
        active_store.append_audit("action_failed", draft, user_id, role_id, draft.error_message)
        return draft

    draft.status = ActionStatus.EXECUTED.value
    draft.external_ticket_id = ticket_id
    draft.error_message = ""
    active_store.save(draft)
    active_store.append_audit("action_executed", draft, user_id, role_id, draft.operator_note)
    return draft


def reject_action(
    draft_id: str,
    user_id: str,
    role: str,
    reason: str = "",
    store: ActionStore | None = None,
) -> ActionDraft:
    active_store = store or ActionStore()
    draft = get_action_draft(draft_id, active_store)
    role_id = resolve_role(role)
    if role_id is None:
        raise ActionPermissionError(f"未知角色：{role}")
    _check_role_scope(role_id, draft.target_slice)
    if draft.role != role_id and role_id != "national_director":
        raise ActionPermissionError(f"角色 `{role_id}` 无权驳回由 `{draft.role}` 创建的草稿。")
    if draft.status == ActionStatus.EXECUTED.value:
        raise ActionStateError("该草稿已执行完成，无法驳回。")

    draft.status = ActionStatus.REJECTED.value
    draft.operator_note = (reason or "").strip()[:200]
    active_store.save(draft)
    active_store.append_audit("action_rejected", draft, user_id, role_id, draft.operator_note)
    return draft
