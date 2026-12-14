"""保存最近一次成功查询的原始行。

贡献度和 Python 沙箱只读这里。模型在参数里写的数字不会进入计算。
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass

_session: ContextVar[str] = ContextVar("analysis_session", default="default")
_frames: dict[str, Frame] = {}


@dataclass(frozen=True)
class Frame:
    columns: list[str]
    rows: list[dict]


def set_session(session_id: str) -> Token:
    return _session.set(session_id or "default")


def reset_session(token: Token) -> None:
    _session.reset(token)


def current_session() -> str:
    return _session.get()


def remember(columns: list[str], rows: list[tuple], session_id: str | None = None) -> None:
    session = session_id or current_session()
    copied = [dict(zip(columns, row)) for row in rows]
    _frames[session] = Frame(list(columns), copied)


def latest_frame(session_id: str | None = None) -> Frame | None:
    return _frames.get(session_id or current_session())


def clear_frames() -> None:
    _frames.clear()
