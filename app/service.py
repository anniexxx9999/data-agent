"""把一次提问跑完，或停在口径确认。"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from agent.graph import build_agent_graph
from security.sql_gateway import resolve_role

ROOT_DIR = Path(__file__).resolve().parent.parent
_graph = None


def get_graph():
    global _graph
    if _graph is None:
        _graph = build_agent_graph()
    return _graph


def set_graph(graph) -> None:
    global _graph
    _graph = graph


def ask(question: str, role: str, user_id: str = "web.user", thread_id: str | None = None) -> dict:
    text = (question or "").strip()
    if not text:
        return _error("请先写一个问题。", code="EMPTY_QUESTION")
    role_id = resolve_role(role)
    if role_id is None:
        return _error(f"未知角色：{role}", code="ROLE_UNKNOWN")
    thread = thread_id or uuid.uuid4().hex[:12]
    app = get_graph()
    if thread_id:
        snapshot = app.get_state({"configurable": {"thread_id": thread}})
        if snapshot.values.get("role") != role_id or snapshot.values.get("user_id") != (user_id or "web.user"):
            return _error("会话已失效，请重新发送问题。", code="THREAD_EXPIRED")
        if snapshot.interrupts:
            return _error("请先完成上一轮的口径确认。", code="THREAD_PENDING")
    pending = {
        "messages": _human(text),
        "step_count": 0,
        "user_id": user_id or "web.user",
        "role": role_id,
        "session_id": thread,
    }
    return _run(app, pending, thread)


def resume(thread_id: str, choice: str) -> dict:
    thread = (thread_id or "").strip()
    if not thread:
        return _error("缺少会话。", code="EMPTY_THREAD")
    if choice is None or str(choice).strip() == "":
        return _error("请选择一个口径。", code="EMPTY_CHOICE")
    return _run(get_graph(), Command(resume=str(choice).strip()), thread)


def record_feedback(thread_id: str, vote: str, reason: str = "", path: Path | None = None) -> dict:
    thread = (thread_id or "").strip()
    if not thread:
        raise ValueError("缺少 thread_id")
    if vote not in {"up", "down"}:
        raise ValueError("vote 只能是 up 或 down")
    record = {
        "thread_id": thread,
        "vote": vote,
        "reason": (reason or "").strip()[:200],
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    target = path or _feedback_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        from eval.observe import emit_score

        emit_score(thread, "user-feedback", 1.0 if vote == "up" else 0.0, record["reason"])
    except Exception:
        return record
    return record


def _run(app, pending, thread_id: str) -> dict:
    config = {"configurable": {"thread_id": thread_id}}
    tools: list[dict] = []
    answers: list[str] = []
    try:
        events = list(app.stream(pending, config, stream_mode="updates"))
    except Exception as exc:
        result = _error(str(exc), thread_id=thread_id)
        _observe_ask(thread_id, pending, result)
        return result
    for event in events:
        if not isinstance(event, dict) or "__interrupt__" in event:
            continue
        for payload in event.values():
            if not isinstance(payload, dict):
                continue
            for message in payload.get("messages") or []:
                if isinstance(message, ToolMessage):
                    tools.append({"name": message.name or "tool", "content": str(message.content)})
                elif isinstance(message, AIMessage) and message.content and not message.tool_calls:
                    answers.append(_text(message.content))
    snapshot = app.get_state(config)
    role = ""
    values = getattr(snapshot, "values", None) or {}
    if isinstance(values, dict):
        role = values.get("role") or ""
    if snapshot.interrupts:
        payload = snapshot.interrupts[0].value
        clarify = payload if isinstance(payload, dict) else {"question": str(payload), "options": []}
        result = {
            "status": "clarify",
            "thread_id": thread_id,
            "role": role,
            "answer": None,
            "clarify": clarify,
            "tools": tools,
            "chart": extract_chart(tools),
            "action_draft": extract_action_draft(tools),
            "message": "",
        }
    else:
        result = {
            "status": "answer",
            "thread_id": thread_id,
            "role": role,
            "answer": "\n".join(part for part in answers if part).strip(),
            "clarify": None,
            "tools": tools,
            "chart": extract_chart(tools),
            "action_draft": extract_action_draft(tools),
            "message": "",
        }
    _observe_ask(thread_id, pending, result)
    return result


def extract_action_draft(tools: list[dict]) -> dict | None:
    for tool in reversed(tools):
        content = str(tool.get("content") or "")
        start = content.find("[action_draft]")
        end = content.find("[/action_draft]")
        if start == -1 or end <= start:
            continue
        raw = content[start + len("[action_draft]") : end].strip()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("draft_id"):
            return payload
    return None


def extract_chart(tools: list[dict]) -> dict | None:
    for tool in reversed(tools):
        content = str(tool.get("content") or "")
        start = content.find("[chart]")
        end = content.find("[/chart]")
        if start == -1 or end <= start:
            continue
        raw = content[start + len("[chart]") : end].strip()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            return payload
    return None


def _human(text: str):
    from langchain_core.messages import HumanMessage

    return [HumanMessage(content=text)]


def _error(message: str, code: str = "ERROR", thread_id: str = "") -> dict:
    return {
        "status": "error",
        "code": code,
        "thread_id": thread_id,
        "role": "",
        "answer": None,
        "clarify": None,
        "tools": [],
        "chart": None,
        "message": message,
    }


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content or "")


def _observe_ask(thread_id: str, pending, result: dict) -> None:
    try:
        from eval.observe import emit_trace

        question = ""
        role = ""
        if isinstance(pending, dict):
            role = str(pending.get("role") or "")
            messages = pending.get("messages") or []
            if messages:
                question = str(getattr(messages[0], "content", ""))[:200]
        answer = result.get("answer") or result.get("message") or ""
        emit_trace(
            "ask",
            session_id=thread_id,
            input={"question": question, "role": role},
            output={
                "status": result.get("status") or "",
                "message": str(answer)[:300],
                "tool_count": len(result.get("tools") or []),
            },
            metadata={"role": result.get("role") or role},
        )
    except Exception:
        return


def _feedback_path() -> Path:
    configured = os.getenv("DATA_AGENT_FEEDBACK_PATH", "app/feedback.jsonl").strip()
    path = Path(configured)
    return path if path.is_absolute() else ROOT_DIR / path
