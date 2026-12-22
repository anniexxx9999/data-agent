"""Action 草稿、状态机与审计记录模型。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum


class ActionStatus(str, Enum):
    PENDING_APPROVAL = "PENDING_APPROVAL"
    EXECUTING = "EXECUTING"
    EXECUTED = "EXECUTED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"


@dataclass
class ActionDraft:
    draft_id: str
    idempotency_key: str
    session_id: str
    user_id: str
    role: str
    action_name: str
    label: str
    execution_mode: str
    status: str
    target_slice: dict[str, str]
    evidence: dict[str, float | str | None]
    sql_queries: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    external_ticket_id: str | None = None
    operator_note: str = ""
    error_message: str = ""

    def to_public_dict(self) -> dict:
        data = asdict(self)
        data.pop("idempotency_key", None)
        return data
