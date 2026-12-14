"""
LangGraph 共享状态板。

messages 是对话记忆。step_count 是步数预算。
pinned_metric 一旦写上，后面的节点不能再私自换口径。
"""

from __future__ import annotations

from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class DataAgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    step_count: int
    pinned_metric: str | None
    needs_clarification: bool
    clarify_question: str
    clarify_options: list[dict]
    semantic_brief: str
    sql_examples: str
    user_id: str
    role: str
    session_id: str
