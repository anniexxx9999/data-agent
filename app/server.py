"""本地问数页面。只绑定 127.0.0.1，不把 execute_sql 暴露到公网。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from actions.engine import (
    ActionNotFoundError,
    ActionPermissionError,
    ActionStateError,
    confirm_action,
    get_action_draft,
    list_actions_for_role,
    list_object_states_for_role,
    reject_action,
    resolve_object_state,
)
from app.service import ask, record_feedback, resume
from eval.observe import trace_turn

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="Enterprise Data Agent")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class AskBody(BaseModel):
    question: str
    thread_id: str | None = None
    role: str = "national_director"
    user_id: str = "web.user"


class ResumeBody(BaseModel):
    choice: str


class FeedbackBody(BaseModel):
    thread_id: str
    vote: str
    reason: str = Field(default="", max_length=200)


class ActionConfirmBody(BaseModel):
    user_id: str = "web.user"
    role: str = "national_director"
    note: str = Field(default="", max_length=200)


class ActionRejectBody(BaseModel):
    user_id: str = "web.user"
    role: str = "national_director"
    reason: str = Field(default="", max_length=200)


class ObjectResolveBody(BaseModel):
    slice_key: str
    user_id: str = "web.user"
    role: str = "national_director"
    note: str = Field(default="", max_length=200)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/api/ask")
def ask_route(body: AskBody) -> dict:
    with trace_turn("web.ask") as trace:
        result = ask(body.question, body.role, body.user_id, body.thread_id)
        trace["session_id"] = result.get("thread_id", "")
    if result.get("code") in {"EMPTY_QUESTION", "ROLE_UNKNOWN"}:
        raise HTTPException(status_code=400, detail=result["message"])
    result["trace_id"] = trace["id"]
    result["trace_export"] = trace["export"]
    return result


@app.post("/api/sessions/{thread_id}/resume")
def resume_route(thread_id: str, body: ResumeBody) -> dict:
    with trace_turn("web.resume") as trace:
        trace["session_id"] = thread_id
        result = resume(thread_id, body.choice)
    if result.get("code") in {"EMPTY_THREAD", "EMPTY_CHOICE"}:
        raise HTTPException(status_code=400, detail=result["message"])
    result["trace_id"] = trace["id"]
    result["trace_export"] = trace["export"]
    return result


@app.post("/api/feedback")
def feedback_route(body: FeedbackBody) -> dict:
    try:
        return record_feedback(body.thread_id, body.vote, body.reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/actions")
def list_actions_route(role: str = "national_director", limit: int = 20) -> dict:
    try:
        return {"items": list_actions_for_role(role=role, limit=limit)}
    except ActionPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.get("/api/objects/states")
def list_object_states_route(role: str = "national_director", limit: int = 50) -> dict:
    try:
        return {"items": list_object_states_for_role(role=role, limit=limit)}
    except ActionPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.post("/api/objects/states/resolve")
def resolve_object_state_route(body: ObjectResolveBody) -> dict:
    try:
        return resolve_object_state(body.slice_key, body.user_id, body.role, body.note)
    except ActionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ActionPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.get("/api/actions/{draft_id}")
def get_action_route(draft_id: str) -> dict:
    try:
        return get_action_draft(draft_id).to_public_dict()
    except ActionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/actions/{draft_id}/confirm")
def confirm_action_route(draft_id: str, body: ActionConfirmBody) -> dict:
    try:
        return confirm_action(draft_id, body.user_id, body.role, body.note).to_public_dict()
    except ActionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ActionPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ActionStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/actions/{draft_id}/reject")
def reject_action_route(draft_id: str, body: ActionRejectBody) -> dict:
    try:
        return reject_action(draft_id, body.user_id, body.role, body.reason).to_public_dict()
    except ActionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ActionPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ActionStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
