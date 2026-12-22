"""保存最近一次成功查询的原始行。

贡献度和 Python 沙箱只读这里。模型在参数里写的数字不会进入计算。
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass

_session: ContextVar[str] = ContextVar("analysis_session", default="default")
_frames: dict[str, Frame] = {}
_evidences: dict[str, EvidenceSnapshot] = {}


@dataclass(frozen=True)
class Frame:
    columns: list[str]
    rows: list[dict]


@dataclass(frozen=True)
class EvidenceSnapshot:
    """跨对象诊断生成的不可变事实快照。Action 规则引擎只读这里，不采信 LLM 自由文本。"""

    session_id: str
    role: str
    user_id: str
    metric: str
    base_period: str
    current_period: str
    target_slice: dict[str, str]
    net_pay_delta: float
    refund_rate_base: float | None
    refund_rate_current: float | None
    refund_rate_delta: float | None
    order_check_status: str
    cohort_check_status: str
    sql_queries: tuple[str, ...] = ()
    repeat_rate_base: float | None = None
    repeat_rate_current: float | None = None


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


def remember_evidence(snapshot: EvidenceSnapshot) -> None:
    _evidences[snapshot.session_id or current_session()] = snapshot


def latest_evidence(session_id: str | None = None) -> EvidenceSnapshot | None:
    return _evidences.get(session_id or current_session())


def clear_frames() -> None:
    _frames.clear()
    _evidences.clear()
