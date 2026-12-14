"""
Sprint 4 入口。

默认不调用模型，直接用华东家电 9 月和 10 月的查询结果做渠道贡献度。
加上 --serve 才启动本机页面。

用法：
  uv run python scripts/run_sprint4.py
  uv run python scripts/run_sprint4.py --serve
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent.attribution import attribute_latest
from agent.frames import remember, reset_session, set_session
from security.sql_gateway import Principal, execute_reviewed

EAST_APPLIANCE_SQL = """
SELECT order_month,
       channel,
       ROUND(SUM(net_pay_amount), 2) AS net_pay_amount
FROM dws_sales_daily
WHERE region = '华东'
  AND category = '家电'
  AND order_month IN ('2026-09', '2026-10')
GROUP BY order_month, channel
"""


def demo() -> None:
    token = set_session("sprint4-demo")
    try:
        execution = execute_reviewed(EAST_APPLIANCE_SQL, Principal("demo.east", "east_ops"))
        print(f"状态：{execution.decision.status}")
        print(f"改写后 SQL：{execution.decision.sql}")
        if execution.decision.status == "denied":
            print(execution.text)
            return
        remember(execution.columns, execution.rows)
        print(
            attribute_latest(
                "net_pay_amount",
                "channel",
                "order_month",
                "2026-09",
                "2026-10",
            )
        )
    finally:
        reset_session(token)


def main() -> None:
    if "--serve" in sys.argv:
        import uvicorn

        host = os.getenv("DATA_AGENT_HOST", "127.0.0.1")
        print(f"监听 {host}:8765 。本机默认是 127.0.0.1。容器里设 DATA_AGENT_HOST=0.0.0.0，端口只发布到 127.0.0.1。")
        uvicorn.run("app.server:app", host=host, port=8765)
        return
    demo()


if __name__ == "__main__":
    main()
