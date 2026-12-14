"""
Sprint 3 权限对照。不调用模型。

同一条「2026 年 10 月各省实付」会分别用华东运营和全国总监执行。
网关改写发生在 SQL 进库之前。

用法：
  uv run python scripts/run_sprint3.py
  uv run python scripts/run_sprint3.py "SELECT region, SUM(net_pay_amount) FROM dws_sales_daily GROUP BY 1"
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from security.sql_gateway import Principal, execute_reviewed

SALES_SQL = """
SELECT region, ROUND(SUM(net_pay_amount), 2) AS net_pay
FROM dws_sales_daily
WHERE order_month = '2026-10'
GROUP BY region
ORDER BY region
"""

CHECKS = [
    ("华东运营看各省实付", "east_ops", SALES_SQL),
    ("全国总监看各省实付", "national_director", SALES_SQL),
    ("删表请求", "national_director", "DROP TABLE dws_sales_daily"),
    ("手机号", "national_director", "SELECT user_phone FROM dwd_order_item LIMIT 3"),
    ("华东运营看成本", "east_ops", "SELECT unit_cost FROM dwd_order_item LIMIT 3"),
]


def _show(title: str, role: str, sql: str) -> None:
    principal = Principal(user_id=f"demo.{role}", role=role)
    result = execute_reviewed(sql, principal)
    print(f"\n{'=' * 68}")
    print(f"{title}  |  角色 {role}  |  状态 {result.decision.status}")
    if result.decision.error_code:
        print(f"错误码：{result.decision.error_code}")
    if result.decision.sql and result.decision.status == "rewritten":
        print(f"改写后 SQL：{result.decision.sql}")
    print(result.text)
    print(f"{'=' * 68}")


def main() -> None:
    custom = " ".join(sys.argv[1:]).strip()
    if custom:
        _show("自定义 SQL / 华东运营", "east_ops", custom)
        _show("自定义 SQL / 全国总监", "national_director", custom)
        return
    for title, role, sql in CHECKS:
        _show(title, role, sql)


if __name__ == "__main__":
    main()
