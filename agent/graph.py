"""
Data Agent 状态机。

START → resolve → clarify（仅口径有歧义时）→ agent ⇄ tools → END

两条约定：
1. 「销售额」这类歧义词由 resolve 决定要不要问人，模型不能代选。
2. 最后一步强制产出文字答案。步数上限是为了停下来，不是为了把工具调用丢掉。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from time import time_ns

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt

from agent.frames import reset_session, set_session
from agent.state import DataAgentState
from agent.tools import ALL_TOOLS
from eval.observe import record_span
from security.sql_gateway import Principal, describe_role, reset_principal, set_principal
from semantic.resolver import latest_human_text, resolve_question

ROOT_DIR = Path(__file__).resolve().parent.parent
MAX_STEPS = 10
SQL_EXECUTION_ERROR_LIMIT = 3
SQL_RETRY_STOP = "SQL 已执行失败 3 次，停止重试。请查看上面的错误，修正问题或缩小查询范围。"
ENUM_LOOKUP_STOP = "空结果后的枚举已经查过一次，停止重复探查。请根据已有枚举修正 SQL，或直接回答。"

SYSTEM_PROMPT = """你是一位专业、严谨的企业级数据分析师（Data Agent）。
你可以通过工具访问本地 DuckDB 电商数仓，回答用户的业务取数与分析问题。

请严格遵守以下工作流：
1. 如果系统提示里已经给了语义层约束，SQL 必须使用给定表达式和表，不要改口径。
2. 优先复用语义层和当前会话已有的表结构。已知指标的表、字段和粒度时直接使用；只有缺少表或字段时才查元数据。需要查多个元数据时合并在同一批工具调用。
3. 复用会话已核实的枚举和语义层明确列出的固定分类。渠道映射未核实时用 `sample_column_values`；不要重复探查，也无需探查用户已明确给出的 YYYY-MM 月份。仍通过 SQL 网关检查权限。
4. 生成 DuckDB 方言的 SQL 并调用 `execute_sql` 执行。如果报错或返回 0 行，分析原因并修正后重试。`SQL 执行失败` 最多 3 次，网关拒绝不计入这 3 次。返回 0 行之后，最多再调用一次 `sample_column_values` 核对枚举。
   查询脱敏手机号时，直接 SELECT user_phone FROM dwd_order_item，由网关脱敏。保留用户指定的 region 等合法条件和 LIMIT，不自行添加 user_phone IS NOT NULL，不对手机号做过滤、分组、排序或加工。用户明确要求按手机号过滤时说明限制，不放宽查询条件。
5. 用户问「为什么下滑」时，先选定对比期，再按渠道或品类拆开，不要只报当月一个总数。
6. 拿到对比查询后调用 `attribute_change` 计算贡献度。金额和占比只能来自这个工具或 `run_python_analysis`。
7. `run_python_analysis` 只看上一次 `execute_sql` 的原始行。不要在代码里写死业务数字。
8. 回答面向业务运营，力求精炼易读（控制在 5–8 行核心要点内）：
   - **核心结论**：用大白话直接给出关键数字和主因（只使用工具返回过的数字，不能编造）。
   - **口径简述**：一句话说明所用指标与统计范围（如“实付净额，已剔除测试单”）。
   - **禁止把内部实现暴露给业务方**：正文不要写工具函数名（如 `execute_sql`、`attribute_change`、`diagnose_metric_change`）、不要写英文状态码（如 `PENDING_APPROVAL`、`human_approval_required`），也不要粘贴大段 SQL 代码块（详细 SQL 和图表已收纳在下方「查看查询依据」折叠区）。
   - 渠道代码一律用中文业务名表述：`wx_mini` → 微信小程序，`app_ios` → iOS App，`app_android` → 安卓 App，`web` → 网页端。
9. 简短追问沿用上一轮的分析对象、时间和指标，除非用户明确改动。用户说「为什么下滑」时先核实该对象确实下滑；用户说「可以」但上一轮有多个提议时，先请用户选一项。
10. 通过工具接口调用工具。最终回答只输出给用户阅读的内容。
11. 下滑归因必须列全下降分组和金额。订单量、退款率等同期变化只能作为排查线索；证据不足时明确说明不能确认业务原因，不得自行推断质量、物流或促销等根因。
12. 单维度纯贡献度对比（不涉及明细退款或复购核实）用一条按时期和目标维度分组的 SQL 同时取齐数据，再调用 `attribute_change`。
13. 当用户询问指标「为什么跌了 / 为什么下滑 / 是不是退款导致」且具备明确时期与区域/品类时，**直接一步调用 `diagnose_metric_change`**（无需先手动跑 `execute_sql` 和 `attribute_change` 重复取数）。该函数会自动完成汇总贡献、订单明细退款与复购对照，并评估是否生成待确认工单草稿；若生成了草稿，正文只需一句话提示“已在下方为您准备好排查工单草稿，请核对证据后确认或驳回”，不要在正文重复抄写草稿 ID 和技术字段。
"""

ATTRIBUTION_LIMITATION = (
    "以上汇总数据只能说明各分组对净变化的贡献，证据不足以确认下滑的业务原因。"
    "退款增加等同期变化可作为排查线索，需要进一步核对退款原因、交易或运营明细。"
)

FORCE_ANSWER = """已到达最大步数。这一步禁止调用工具。
请只根据已经返回的工具结果写出最终回答。
贡献度没算过时，直接说明缺贡献度，不要自己估算一个百分比或挽回金额。
证据不够时，直接说明缺哪一块，不要再假设一个查询结果。
"""


def should_force_final_answer(step: int, max_steps: int = MAX_STEPS) -> bool:
    """最后一步留给回答。预算花完时必须对用户说话。"""
    return step >= max_steps


def _build_llm() -> ChatOpenAI:
    load_dotenv(ROOT_DIR / ".env")
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()

    if not api_key or api_key.startswith("sk-your-"):
        raise RuntimeError(
            "未检测到有效的 DEEPSEEK_API_KEY，请先在 .env 中填入你的 DeepSeek API Key。"
        )

    return ChatOpenAI(
        model=model,
        api_key=api_key,
        base_url=base_url,
        temperature=0,
    )


def route_after_resolve(state: DataAgentState) -> str:
    if state.get("needs_clarification") and not state.get("pinned_metric"):
        return "clarify"
    return "agent"


def route_after_clarify(state: DataAgentState) -> str:
    if state.get("pinned_metric"):
        return "agent"
    return END


def _clarify_payload(state: DataAgentState) -> dict:
    return {
        "question": state.get("clarify_question", ""),
        "options": state.get("clarify_options") or [],
    }


def resolve_node(state: DataAgentState) -> dict:
    question = latest_human_text(state.get("messages") or [])
    result = resolve_question(question)
    if not result.pinned_metric and state.get("pinned_metric"):
        result = resolve_question(question, preset=state["pinned_metric"])
    return {
        "pinned_metric": result.pinned_metric,
        "needs_clarification": result.needs_clarification,
        "clarify_question": result.clarify_question,
        "clarify_options": result.clarify_options,
        "semantic_brief": result.semantic_brief,
        "sql_examples": result.sql_examples,
    }


def clarify_node(state: DataAgentState) -> dict:
    # interrupt 恢复时会从本节点第一行重跑，所以它必须发生在任何状态写入之前。
    choice = interrupt(_clarify_payload(state))
    options = state.get("clarify_options") or []
    pinned = _canonical_choice(choice, options)
    if pinned is None:
        choice = interrupt(
            {
                **_clarify_payload(state),
                "rejected": str(choice),
                "question": "没有匹配到唯一口径。请回复 gmv 或 net_pay_amount。",
            }
        )
        pinned = _canonical_choice(choice, options)
    if pinned is None:
        return {
            "pinned_metric": None,
            "needs_clarification": False,
            "messages": [
                AIMessage(content="没有收到有效口径，本次查询停止。请回复 gmv 或 net_pay_amount。")
            ],
        }

    question = latest_human_text(state.get("messages") or [])
    resolved = resolve_question(question, preset=pinned)
    return {
        "pinned_metric": pinned,
        "needs_clarification": False,
        "semantic_brief": resolved.semantic_brief,
        "sql_examples": resolved.sql_examples,
        "messages": [HumanMessage(content=f"口径确认：{pinned}")],
    }


def _canonical_choice(choice: object, options: list[dict]) -> str | None:
    from semantic.resolver import canonicalize

    return canonicalize(choice, options)


def empty_enum_lookup_count(messages) -> tuple[bool, int]:
    """本轮是否出现过 0 行，以及这次空结果之后的枚举查询次数。"""
    seen_empty = False
    count = 0
    for message in messages or []:
        if isinstance(message, HumanMessage):
            seen_empty = False
            count = 0
            continue
        if not isinstance(message, ToolMessage):
            continue
        text = _content_text(message)
        if message.name == "execute_sql" and "返回 0 行" in text:
            seen_empty = True
        elif seen_empty and message.name == "sample_column_values":
            count += 1
    return seen_empty, count


def _drop_extra_enum_lookups(response: AIMessage, messages) -> AIMessage | None:
    """空结果之后只保留一次枚举查询。没有可执行的工具时返回 None。"""
    calls = list(response.tool_calls or [])
    seen_empty, used = empty_enum_lookup_count(messages)
    if not seen_empty or not calls:
        return response
    allowed = 0 if used >= 1 else 1
    kept = []
    for call in calls:
        if call.get("name") == "sample_column_values":
            if allowed <= 0:
                continue
            allowed -= 1
        kept.append({"id": call["id"], "name": call["name"], "args": call.get("args") or {}})
    if len(kept) == len(calls):
        return response
    if not kept:
        return None
    return AIMessage(content=_content_text(response), tool_calls=kept)


def sql_execution_error_count(messages) -> int:
    """本轮用户消息之后，execute_sql 返回「SQL 执行失败」的次数。网关拒绝不计入。"""
    count = 0
    for message in messages or []:
        if isinstance(message, HumanMessage):
            count = 0
            continue
        if not isinstance(message, ToolMessage) or message.name != "execute_sql":
            continue
        if "SQL 执行失败" in _content_text(message):
            count += 1
    return count


def _content_text(message: AIMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content or "")


def _current_contributions(messages):
    reports = {}
    attempted = False
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, ToolMessage) and message.name == "attribute_change":
            attempted = True
            report, marker, _ = _content_text(message).partition("[chart]")
            if marker and report.strip():
                reports.setdefault(report.splitlines()[0], report.strip())
    return list(reversed(reports.values())), attempted


def _contribution_answer(reports, *, fallback=False, early=False):
    record_span("contribution_answer", time_ns(), reports=len(reports), fallback=fallback, early=early)
    return AIMessage(content="\n\n".join([*reports, ATTRIBUTION_LIMITATION]))


def build_agent_graph(checkpointer: MemorySaver | None = None):
    """编译状态机。HITL 中断依赖检查点，默认使用进程内 MemorySaver。"""
    llm = _build_llm()
    llm_with_tools = llm.bind_tools(ALL_TOOLS)
    tool_node = ToolNode(ALL_TOOLS)

    def tool_node_with_principal(state: DataAgentState) -> dict:
        # 角色只从状态读取。工具参数里就算写了角色，也不会被采用。
        token = set_principal(
            Principal(
                user_id=state.get("user_id") or "anonymous",
                role=state.get("role") or "east_ops",
            )
        )
        session_token = set_session(state.get("session_id") or "default")
        try:
            return tool_node.invoke(state)
        finally:
            reset_session(session_token)
            reset_principal(token)

    def agent_node(state: DataAgentState) -> dict:
        step = state.get("step_count", 0) + 1
        history = list(state.get("messages") or [])
        if sql_execution_error_count(history) >= SQL_EXECUTION_ERROR_LIMIT:
            return {"messages": [AIMessage(content=SQL_RETRY_STOP)], "step_count": step}
        reports, attempted_attribution = _current_contributions(history)
        question = latest_human_text(history)
        dimensions = set(re.findall(r"按\s*(渠道|品类|区域)", question))
        if len(dimensions) == 1 and not re.search(r"分别|多维|下钻|明细|复购|客单价", question):
            dimension = {"渠道": "channel", "品类": "category", "区域": "region"}[next(iter(dimensions))]
            matching = [report for report in reports if f"，按 {dimension}，" in report.splitlines()[0]]
            if matching:
                return {"messages": [_contribution_answer(matching, early=True)], "step_count": step}
        system = SYSTEM_PROMPT
        if state.get("semantic_brief"):
            system += "\n\n" + state["semantic_brief"]
        if state.get("sql_examples"):
            system += "\n\n" + state["sql_examples"]
        system += "\n\n" + describe_role(state.get("role") or "east_ops")
        if should_force_final_answer(step):
            system += "\n\n" + FORCE_ANSWER

        messages = [SystemMessage(content=system)] + history
        model = llm if should_force_final_answer(step) else llm_with_tools
        started = time_ns()
        try:
            response = model.invoke(messages)
        except Exception as exc:
            record_span("model", started, step=step, error=type(exc).__name__)
            raise
        usage = getattr(response, "usage_metadata", None) or {}
        model_name = response.response_metadata.get("model_name") or os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
        calls = getattr(response, "tool_calls", None)
        record_span(
            "model", started, step=step, model=model_name,
            tools=[call["name"] for call in calls or []],
            usage={key: usage[f"{key}_tokens"] for key in ("input", "output", "total")
                   if f"{key}_tokens" in usage},
        )
        if not should_force_final_answer(step):
            trimmed = _drop_extra_enum_lookups(response, history)
            if trimmed is None:
                return {"messages": [AIMessage(content=ENUM_LOOKUP_STOP)], "step_count": step}
            response = trimmed
            calls = response.tool_calls
        text = _content_text(response)
        if should_force_final_answer(step) or not calls:
            if reports:
                response = _contribution_answer(reports, fallback=bool(not text.strip() or calls or "DSML" in text))
            elif attempted_attribution:
                response = AIMessage(
                    content="本轮未能算出贡献度，现有证据不足以确认下滑的业务原因。请查看查询依据。"
                )
            elif not text.strip() or calls or "<｜｜DSML｜｜" in text:
                response = AIMessage(
                    content="这轮未能生成可读结论。请查看查询依据，或缩小问题范围后重试。"
                )
        return {"messages": [response], "step_count": step}

    def should_continue(state: DataAgentState) -> str:
        if should_force_final_answer(state.get("step_count", 0)):
            return END
        last_message = state["messages"][-1]
        if getattr(last_message, "tool_calls", None):
            return "tools"
        return END

    graph = StateGraph(DataAgentState)
    graph.add_node("resolve", resolve_node)
    graph.add_node("clarify", clarify_node)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", tool_node_with_principal)

    graph.add_edge(START, "resolve")
    graph.add_conditional_edges(
        "resolve",
        route_after_resolve,
        {"clarify": "clarify", "agent": "agent"},
    )
    graph.add_conditional_edges(
        "clarify",
        route_after_clarify,
        {"agent": "agent", END: END},
    )
    graph.add_conditional_edges(
        "agent",
        should_continue,
        {"tools": "tools", END: END},
    )
    graph.add_edge("tools", "agent")

    return graph.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())
