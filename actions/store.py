"""Action 草稿持久化（SQLite）与不可抵赖审计日志（JSONL）。"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from actions.models import ActionDraft

ROOT_DIR = Path(__file__).resolve().parent.parent


def _db_path(custom: Path | None = None) -> Path:
    if custom is not None:
        return custom
    configured = os.getenv("DATA_AGENT_ACTIONS_DB", "data/actions.db").strip()
    path = Path(configured)
    return path if path.is_absolute() else ROOT_DIR / path


def _audit_path(custom: Path | None = None) -> Path:
    if custom is not None:
        return custom
    configured = os.getenv("DATA_AGENT_ACTION_AUDIT_PATH", "security/action_audit.jsonl").strip()
    path = Path(configured)
    return path if path.is_absolute() else ROOT_DIR / path


def canonical_slice_key(target_slice: dict[str, str]) -> str:
    """生成跨会话唯一的业务切片键，用于业务对象状态写回与在途防重。"""
    ordered = ["order_month", "region", "category", "channel"]
    parts = [f"{k}={target_slice[k]}" for k in ordered if target_slice.get(k)]
    extras = sorted(k for k in target_slice if k not in ordered and target_slice.get(k))
    parts.extend(f"{k}={target_slice[k]}" for k in extras)
    return "|".join(parts)


class ActionStore:
    def __init__(self, db_path: Path | None = None, audit_path: Path | None = None) -> None:
        self.db_path = _db_path(db_path)
        self.audit_path = _audit_path(audit_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS action_drafts (
                    draft_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    session_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    label TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    target_slice_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    sql_queries_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    external_ticket_id TEXT,
                    operator_note TEXT DEFAULT '',
                    error_message TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS object_states (
                    slice_key TEXT PRIMARY KEY,
                    object_type TEXT NOT NULL,
                    target_slice_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    draft_id TEXT NOT NULL,
                    external_ticket_id TEXT,
                    updated_by TEXT NOT NULL,
                    role TEXT NOT NULL,
                    note TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )

    def _row_to_draft(self, row: sqlite3.Row) -> ActionDraft:
        return ActionDraft(
            draft_id=row["draft_id"],
            idempotency_key=row["idempotency_key"],
            session_id=row["session_id"],
            user_id=row["user_id"],
            role=row["role"],
            action_name=row["action_name"],
            label=row["label"],
            execution_mode=row["execution_mode"],
            status=row["status"],
            target_slice=json.loads(row["target_slice_json"]),
            evidence=json.loads(row["evidence_json"]),
            sql_queries=json.loads(row["sql_queries_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            external_ticket_id=row["external_ticket_id"],
            operator_note=row["operator_note"] or "",
            error_message=row["error_message"] or "",
        )

    def get_by_id(self, draft_id: str) -> ActionDraft | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM action_drafts WHERE draft_id = ?", (draft_id,)
            ).fetchone()
        return self._row_to_draft(row) if row else None

    def get_by_idempotency_key(self, key: str) -> ActionDraft | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM action_drafts WHERE idempotency_key = ?", (key,)
            ).fetchone()
        return self._row_to_draft(row) if row else None

    def latest_for_session(self, session_id: str) -> ActionDraft | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM action_drafts WHERE session_id = ? ORDER BY created_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return self._row_to_draft(row) if row else None

    def list_drafts(self, limit: int = 20) -> list[ActionDraft]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM action_drafts ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [self._row_to_draft(r) for r in rows]

    def upsert_object_state(
        self,
        *,
        slice_key: str,
        object_type: str,
        target_slice: dict[str, str],
        status: str,
        action_name: str,
        draft_id: str,
        external_ticket_id: str | None,
        updated_by: str,
        role: str,
        note: str = "",
    ) -> dict:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO object_states (
                    slice_key, object_type, target_slice_json, status, action_name,
                    draft_id, external_ticket_id, updated_by, role, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slice_key) DO UPDATE SET
                    status = excluded.status,
                    action_name = excluded.action_name,
                    draft_id = excluded.draft_id,
                    external_ticket_id = excluded.external_ticket_id,
                    updated_by = excluded.updated_by,
                    role = excluded.role,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (
                    slice_key,
                    object_type,
                    json.dumps(target_slice, ensure_ascii=False),
                    status,
                    action_name,
                    draft_id,
                    external_ticket_id,
                    updated_by,
                    role,
                    (note or "")[:200],
                    now,
                ),
            )
        return self.get_object_state(slice_key) or {}

    @staticmethod
    def _row_to_state(row: sqlite3.Row) -> dict:
        return {
            "slice_key": row["slice_key"],
            "object_type": row["object_type"],
            "target_slice": json.loads(row["target_slice_json"]),
            "status": row["status"],
            "action_name": row["action_name"],
            "draft_id": row["draft_id"],
            "external_ticket_id": row["external_ticket_id"],
            "updated_by": row["updated_by"],
            "role": row["role"],
            "note": row["note"] or "",
            "updated_at": row["updated_at"],
        }

    def get_object_state(self, slice_key: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM object_states WHERE slice_key = ?", (slice_key,)
            ).fetchone()
        return self._row_to_state(row) if row else None

    def list_object_states(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM object_states ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [self._row_to_state(r) for r in rows]

    def save(self, draft: ActionDraft) -> ActionDraft:
        now = datetime.now().isoformat(timespec="seconds")
        if not draft.created_at:
            draft.created_at = now
        draft.updated_at = now
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO action_drafts (
                    draft_id, idempotency_key, session_id, user_id, role,
                    action_name, label, execution_mode, status,
                    target_slice_json, evidence_json, sql_queries_json,
                    created_at, updated_at, external_ticket_id, operator_note, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(draft_id) DO UPDATE SET
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    external_ticket_id = excluded.external_ticket_id,
                    operator_note = excluded.operator_note,
                    error_message = excluded.error_message
                """,
                (
                    draft.draft_id,
                    draft.idempotency_key,
                    draft.session_id,
                    draft.user_id,
                    draft.role,
                    draft.action_name,
                    draft.label,
                    draft.execution_mode,
                    draft.status,
                    json.dumps(draft.target_slice, ensure_ascii=False),
                    json.dumps(draft.evidence, ensure_ascii=False),
                    json.dumps(draft.sql_queries, ensure_ascii=False),
                    draft.created_at,
                    draft.updated_at,
                    draft.external_ticket_id,
                    draft.operator_note,
                    draft.error_message,
                ),
            )
        return draft

    def append_audit(self, event: str, draft: ActionDraft, actor_user_id: str, actor_role: str, note: str = "") -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "event": event,
            "draft_id": draft.draft_id,
            "session_id": draft.session_id,
            "actor_user_id": actor_user_id,
            "actor_role": actor_role,
            "action_name": draft.action_name,
            "status": draft.status,
            "target_slice": draft.target_slice,
            "evidence": draft.evidence,
            "external_ticket_id": draft.external_ticket_id,
            "note": (note or "")[:200],
        }
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
