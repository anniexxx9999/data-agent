"""
Sprint 1 交互式命令行入口：
实时打印 Agent 每一步的工具调用轨迹（Trace），方便你观察它的思考、查表、纠错过程。

用法：
  uv run python scripts/run_sprint1.py "2026年10月微信小程序的销售额是多少？"
  uv run python scripts/run_sprint1.py   # 不带参数则进入交互模式
"""

from __future__ import annotations

import sys
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent.graph import build_agent_graph


def run_question(app, question: str) -> None:
    print(f"\n{'=' * 68}")
    print(f"用户问题：{question}")
    print(f"{'=' * 68}")

    inputs = {"messages": [HumanMessage(content=question)], "step_count": 0}
    step = 0
    config = {"configurable": {"thread_id": "sprint1"}}

    for event in app.stream(inputs, config, stream_mode="updates"):
        if "__interrupt__" in event:
            print("\n这个问题触发了口径确认。Sprint 1 入口不会代选口径。")
            print("请改用: uv run python scripts/run_sprint2.py \"你的问题\"")
            return
        for node_name, payload in event.items():
            for msg in payload.get("messages", []):
                if isinstance(msg, AIMessage) and msg.tool_calls:
                    step += 1
                    print(f"\n[Step {step} | Agent 决定调用工具]")
                    for tc in msg.tool_calls:
                        print(f"  -> {tc['name']}({tc['args']})")
                elif isinstance(msg, ToolMessage):
                    preview = msg.content if len(msg.content) <= 500 else msg.content[:500] + "\n...（已截断）"
                    print(f"\n[工具返回 | {msg.name}]\n{preview}")
                elif isinstance(msg, AIMessage) and msg.content:
                    print(f"\n{'-' * 68}")
                    print(f"[最终回答]\n{msg.content}")
                    print(f"{'-' * 68}")


def main() -> None:
    app = build_agent_graph()

    if len(sys.argv) > 1:
        question = " ".join(sys.argv[1:])
        run_question(app, question)
        return

    print("Sprint 1 Data Agent 已启动（输入 q 退出）。推荐试这 3 个问题：")
    print("  1) 2026年10月各区域的实付净额分别是多少？")
    print("  2) 2026年10月微信小程序的销售额是多少？   <-- 重点观察裸 Agent 会怎么踩口径坑！")
    print("  3) 2026年10月华东区家电实付金额为什么下滑了？按渠道拆解原因")

    while True:
        try:
            q = input("\n请输入问题 > ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not q or q.lower() in {"q", "quit", "exit"}:
            break
        run_question(app, q)


if __name__ == "__main__":
    main()
