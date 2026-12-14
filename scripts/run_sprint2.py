"""
Sprint 2 命令行入口。

口径有歧义时，进程会停住问你。检查点在本次进程的内存里，
所以选择必须在同一次运行中输入，不能拆成两个进程。

这个入口固定用全国总监角色，方便和 Sprint 2 的口径结果对照。
行级权限的差异用 scripts/run_sprint3.py 看。

用法：
  uv run python scripts/run_sprint2.py "2026年10月微信小程序的销售额是多少？"
  uv run python scripts/run_sprint2.py "2026年10月华东区家电实付金额为什么下滑了？按渠道拆解原因"
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent.graph import build_agent_graph


def _print_event(event: dict) -> None:
    if "__interrupt__" in event:
        return
    for node_name, payload in event.items():
        if not isinstance(payload, dict):
            continue
        if node_name == "resolve":
            if payload.get("needs_clarification"):
                print("\n[语义层] 这个问题命中了有歧义的业务词，先问人，不调用模型。")
            elif payload.get("pinned_metric"):
                print(f"\n[语义层] 已锁定指标：{payload['pinned_metric']}")
            else:
                print("\n[语义层] 没有锁定单一指标，继续查表。")
            brief = payload.get("semantic_brief") or ""
            if brief:
                print("\n".join(brief.splitlines()[:8]))
        for message in payload.get("messages") or []:
            if isinstance(message, AIMessage) and message.tool_calls:
                print("\n[Agent 决定调用工具]")
                for call in message.tool_calls:
                    print(f"  -> {call['name']}({call['args']})")
            elif isinstance(message, ToolMessage):
                preview = message.content if len(message.content) <= 500 else message.content[:500] + "\n...（已截断）"
                print(f"\n[工具返回 | {message.name}]\n{preview}")
            elif isinstance(message, AIMessage) and message.content:
                print(f"\n{'-' * 68}")
                print(f"[最终回答]\n{message.content}")
                print(f"{'-' * 68}")
            elif isinstance(message, HumanMessage) and "口径确认" in str(message.content):
                print(f"\n[用户确认] {message.content}")


def _print_interrupt(payload: dict) -> None:
    print(f"\n{payload.get('question') or '请选择口径'}")
    if payload.get("rejected") is not None:
        print(f"刚才的回复无法识别：{payload['rejected']}")
    for index, option in enumerate(payload.get("options") or [], start=1):
        print(f"  {index}. {option['id']}  {option['label']}  {option['expr']}")
        print(f"     {option['note']}")


def _read_choice(preset: list[str]) -> str | None:
    if preset:
        return preset.pop(0)
    if not sys.stdin.isatty():
        print("\n当前不是交互终端，所以停在这里，没有代你选口径。")
        print("请在本机终端重跑同一条命令，看到选项后输入 gmv 或 net_pay_amount。")
        return None
    try:
        return input("\n请输入口径 id > ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def run_question(question: str, choose: str | None = None) -> int:
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()[:8]
    thread_id = f"sprint2-{digest}"
    print(f"\n{'=' * 68}")
    print(f"用户问题：{question}")
    print(f"thread_id：{thread_id}")
    print("检查点只活在这次进程里。口径确认要在同一次运行中完成。")
    print(f"{'=' * 68}")

    app = build_agent_graph()
    config = {"configurable": {"thread_id": thread_id}}
    pending: object = {
        "messages": [HumanMessage(content=question)],
        "step_count": 0,
        "user_id": "demo.director",
        "role": "national_director",
        "session_id": thread_id,
    }
    remaining = [choose] if choose else []

    while True:
        for event in app.stream(pending, config, stream_mode="updates"):
            _print_event(event)
        snapshot = app.get_state(config)
        if not snapshot.interrupts:
            return 0
        payload = snapshot.interrupts[0].value
        _print_interrupt(payload)
        choice = _read_choice(remaining)
        if choice is None:
            return 2
        pending = Command(resume=choice)


def main() -> None:
    choose = None
    args = sys.argv[1:]
    if "--choose" in args:
        index = args.index("--choose")
        choose = args[index + 1]
        del args[index : index + 2]
    if not args:
        print("用法：uv run python scripts/run_sprint2.py \"你的问题\"")
        return
    raise SystemExit(run_question(" ".join(args), choose=choose))


if __name__ == "__main__":
    main()
