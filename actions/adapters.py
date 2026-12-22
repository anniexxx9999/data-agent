"""外部动作执行适配器抽象：
- 未配置 ACTION_WEBHOOK_URL 时自动回退 MockTicketAdapter（离线开发与 CI 零外部副作用）。
- 配置 ACTION_WEBHOOK_URL 时走 WebhookActionAdapter（标准 JSON + 可选 HMAC-SHA256 签名 + 超时重试），
  可直接对接钉钉、飞书、Slack、Jira、n8n、Make 或企业内部工单网关。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import datetime
from typing import Protocol

import httpx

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


class WebhookActionAdapter:
    """通用 HTTP Webhook 适配器，支持 HMAC-SHA256 签名、超时控制与 5xx/网络重试。"""

    def __init__(
        self,
        url: str,
        secret: str = "",
        timeout_seconds: float = 8.0,
        max_retries: int = 2,
        client: httpx.Client | None = None,
    ) -> None:
        self.url = url.strip()
        self.secret = secret.strip()
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(0, int(max_retries))
        self._client = client

    def build_payload(self, draft: ActionDraft, note: str = "") -> dict:
        return {
            "event": "data_agent.action.confirmed",
            "draft_id": draft.draft_id,
            "idempotency_key": draft.idempotency_key,
            "action_name": draft.action_name,
            "label": draft.label,
            "target_slice": draft.target_slice,
            "evidence": draft.evidence,
            "operator_note": note or draft.operator_note,
            "confirmed_at": datetime.now().isoformat(timespec="seconds"),
        }

    def build_headers(self, body_bytes: bytes) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "enterprise-data-agent/1.0",
        }
        if self.secret:
            sig = hmac.new(self.secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
            headers["X-Signature-256"] = f"sha256={sig}"
        return headers

    def execute(self, draft: ActionDraft, note: str = "") -> str:
        payload = self.build_payload(draft, note)
        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = self.build_headers(body_bytes)

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                if self._client is not None:
                    resp = self._client.post(
                        self.url,
                        content=body_bytes,
                        headers=headers,
                        timeout=self.timeout_seconds,
                    )
                else:
                    with httpx.Client(timeout=self.timeout_seconds) as client:
                        resp = client.post(self.url, content=body_bytes, headers=headers)

                if resp.status_code >= 500 and attempt < self.max_retries:
                    last_error = RuntimeError(f"Webhook 返回 {resp.status_code}")
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"Webhook 请求失败（HTTP {resp.status_code}）：{resp.text[:200]}")

                return self._extract_ticket_id(resp, draft)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < self.max_retries:
                    continue
                raise RuntimeError(f"Webhook 网络请求失败：{exc}") from exc

        raise RuntimeError(f"Webhook 重试后仍失败：{last_error}")

    @staticmethod
    def _extract_ticket_id(resp: httpx.Response, draft: ActionDraft) -> str:
        try:
            data = resp.json()
            if isinstance(data, dict):
                for key in ("ticket_id", "id", "external_ticket_id"):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        except ValueError:
            pass
        digest = hashlib.sha256(draft.idempotency_key.encode("utf-8")).hexdigest()[:8].upper()
        return f"WHK-{digest}"


def default_adapter() -> ActionAdapter:
    url = os.getenv("ACTION_WEBHOOK_URL", "").strip()
    if not url:
        return MockTicketAdapter()
    secret = os.getenv("ACTION_WEBHOOK_SECRET", "").strip()
    timeout = float(os.getenv("ACTION_WEBHOOK_TIMEOUT_SECONDS", "8") or "8")
    retries = int(os.getenv("ACTION_WEBHOOK_MAX_RETRIES", "2") or "2")
    return WebhookActionAdapter(url=url, secret=secret, timeout_seconds=timeout, max_retries=retries)
