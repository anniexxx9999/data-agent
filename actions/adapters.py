"""外部动作执行适配器抽象。v0 默认使用本地 Mock 工单适配器，v1 可替换为钉钉/Jira/TAPD Webhook。"""

from __future__ import annotations

import hashlib
from typing import Protocol

from actions.models import ActionDraft


class ActionAdapter(Protocol):
    def execute(self, draft: ActionDraft, note: str = "") -> str:
        """执行外部动作并返回外部工单/回执 ID。"""
        ...


class MockTicketAdapter:
    """本地确定性工单适配器：用于开发、演示和自动化回归测试，不产生外部网络调用。"""

    def execute(self, draft: ActionDraft, note: str = "") -> str:
        digest = hashlib.sha256(draft.idempotency_key.encode("utf-8")).hexdigest()[:8].upper()
        return f"TKT-{digest}"
