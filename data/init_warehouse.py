"""
构建本地四层模拟电商数仓（DuckDB）：
- ods_orders          : 原始订单表（含测试单、取消单、退款单）
- dwd_order_item      : 订单商品明细表（含敏感列 user_phone、unit_cost，用于 Sprint 3 列级权限测试）
- dws_sales_daily     : 按日×区域×品类×渠道汇总表（用于测试多粒度表选择）
- ads_user_retention  : 按月×区域×渠道复购率汇总表

刻意埋入的 3 个真实企业数据坑 + 1 个归因剧情：
1. 口径歧义：order_amount（GMV，含取消/退款）vs pay_amount（实付净额，仅 paid 且非 test 单）。
2. 脏枚举值：channel 存英文缩写 wx_mini / app_ios / app_android / web，而非中文“微信小程序”。
3. 敏感字段与行级隔离：dwd_order_item 含 user_phone、unit_cost，且含 region 字段用于行级权限改写。
4. 归因剧情：2026-10 华东区「家电」品类在 wx_mini 渠道订单量下滑且退款率飙升，导致实付净额明显下跌。
"""

from __future__ import annotations

import random
from datetime import date, timedelta
from pathlib import Path

import duckdb

DB_PATH = Path(__file__).resolve().parent / "warehouse.duckdb"

REGIONS = ["华东", "华南", "华北", "西南"]
REGION_WEIGHTS = [0.38, 0.27, 0.20, 0.15]

CATEGORIES = {
    "家电": (1200, 3800, 0.68),   # (min_price, max_price, cost_ratio)
    "数码": (800, 4500, 0.72),
    "服饰": (120, 680, 0.42),
    "美妆": (150, 900, 0.35),
    "食品": (40, 220, 0.55),
}
CATEGORY_NAMES = list(CATEGORIES.keys())
CATEGORY_WEIGHTS = [0.22, 0.20, 0.24, 0.18, 0.16]

CHANNELS = ["wx_mini", "app_ios", "app_android", "web"]
CHANNEL_WEIGHTS = [0.36, 0.28, 0.26, 0.10]


def generate_orders(seed: int = 2026) -> list[tuple]:
    rng = random.Random(seed)
    start_dt = date(2026, 7, 1)
    end_dt = date(2026, 11, 30)
    total_days = (end_dt - start_dt).days + 1

    # 生成 1800 个用户及其归属区域
    users = [
        (f"U{10000 + i}", f"138{rng.randint(1000, 9999)}{rng.randint(1000, 9999)}")
        for i in range(1800)
    ]

    rows: list[tuple] = []
    order_seq = 1

    for day_idx in range(total_days):
        cur_dt = start_dt + timedelta(days=day_idx)
        dt_str = cur_dt.isoformat()
        is_oct = cur_dt.year == 2026 and cur_dt.month == 10

        # 每天生成 70~95 笔订单
        daily_cnt = rng.randint(70, 95)
        for _ in range(daily_cnt):
            region = rng.choices(REGIONS, weights=REGION_WEIGHTS, k=1)[0]
            category = rng.choices(CATEGORY_NAMES, weights=CATEGORY_WEIGHTS, k=1)[0]
            channel = rng.choices(CHANNELS, weights=CHANNEL_WEIGHTS, k=1)[0]

            # 归因剧情：2026-10 华东 + 家电 + wx_mini 流量下滑约 30%
            if is_oct and region == "华东" and category == "家电" and channel == "wx_mini":
                if rng.random() < 0.30:
                    continue

            user_id, user_phone = rng.choice(users)
            min_p, max_p, cost_ratio = CATEGORIES[category]
            unit_price = round(rng.uniform(min_p, max_p), 2)
            qty = rng.choices([1, 2, 3], weights=[0.78, 0.17, 0.05], k=1)[0]
            order_amount = round(unit_price * qty, 2)
            unit_cost = round(unit_price * cost_ratio, 2)

            # 订单状态分布（含 ~2% 测试单）
            r = rng.random()
            if r < 0.02:
                status = "test"
            else:
                # 归因剧情：2026-10 华东 + 家电 + wx_mini 退款率从 6% 飙升至 28%
                refund_prob = (
                    0.28
                    if (is_oct and region == "华东" and category == "家电" and channel == "wx_mini")
                    else 0.06
                )
                cancel_prob = 0.07
                if r < 0.02 + refund_prob:
                    status = "refunded"
                elif r < 0.02 + refund_prob + cancel_prob:
                    status = "cancelled"
                else:
                    status = "paid"

            # 实付净额：仅 paid 状态有实付金额（随机叠 0~10% 满减券）；其他状态实付为 0
            discount = round(rng.uniform(0.0, 0.10), 2)
            pay_amount = round(order_amount * (1 - discount), 2) if status == "paid" else 0.0

            rows.append(
                (
                    f"ORD{order_seq:07d}",
                    dt_str,
                    user_id,
                    user_phone,
                    region,
                    category,
                    channel,
                    status,
                    qty,
                    unit_price,
                    unit_cost,
                    order_amount,
                    pay_amount,
                )
            )
            order_seq += 1

    return rows


def build_warehouse(db_path: Path = DB_PATH) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    rows = generate_orders()
    con = duckdb.connect(str(db_path))

    # 1. ODS 层：原始订单表
    con.execute(
        """
        CREATE TABLE ods_orders (
            order_id      VARCHAR PRIMARY KEY,
            dt            DATE,
            user_id       VARCHAR,
            user_phone    VARCHAR,
            region        VARCHAR,
            category      VARCHAR,
            channel       VARCHAR,
            order_status  VARCHAR,
            qty           INTEGER,
            unit_price    DOUBLE,
            unit_cost     DOUBLE,
            order_amount  DOUBLE,
            pay_amount    DOUBLE
        );
        """
    )
    con.executemany(
        "INSERT INTO ods_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )

    # 2. DWD 层：订单商品明细表（过滤测试单？故意保留 order_status，考验口径意识）
    con.execute(
        """
        CREATE TABLE dwd_order_item AS
        SELECT
            order_id,
            dt,
            strftime(dt, '%Y-%m') AS order_month,
            user_id,
            user_phone,
            region,
            category,
            channel,
            order_status,
            qty,
            unit_price,
            unit_cost,
            order_amount,
            pay_amount,
            ROUND(pay_amount - (CASE WHEN order_status = 'paid' THEN unit_cost * qty ELSE 0 END), 2) AS gross_profit
        FROM ods_orders;
        """
    )

    # 3. DWS 层：日汇总表（已剔除 test 测试单，按日×区域×品类×渠道聚合）
    con.execute(
        """
        CREATE TABLE dws_sales_daily AS
        SELECT
            dt,
            strftime(dt, '%Y-%m') AS order_month,
            region,
            category,
            channel,
            COUNT(*) AS total_order_cnt,
            COUNT(*) FILTER (WHERE order_status = 'paid') AS paid_order_cnt,
            COUNT(*) FILTER (WHERE order_status = 'refunded') AS refund_order_cnt,
            ROUND(SUM(order_amount), 2) AS gmv,
            ROUND(SUM(pay_amount), 2) AS net_pay_amount,
            ROUND(SUM(gross_profit), 2) AS gross_profit
        FROM dwd_order_item
        WHERE order_status != 'test'
        GROUP BY 1, 2, 3, 4, 5;
        """
    )

    # 4. ADS 层：月度用户复购指标表（已剔除 test，仅统计 paid 订单）
    con.execute(
        """
        CREATE TABLE ads_user_retention AS
        WITH user_monthly AS (
            SELECT
                strftime(dt, '%Y-%m') AS order_month,
                region,
                channel,
                user_id,
                COUNT(*) AS paid_orders
            FROM dwd_order_item
            WHERE order_status = 'paid'
            GROUP BY 1, 2, 3, 4
        )
        SELECT
            order_month,
            region,
            channel,
            COUNT(DISTINCT user_id) AS active_buyers,
            COUNT(DISTINCT user_id) FILTER (WHERE paid_orders >= 2) AS repeat_buyers,
            ROUND(
                COUNT(DISTINCT user_id) FILTER (WHERE paid_orders >= 2) * 1.0
                / NULLIF(COUNT(DISTINCT user_id), 0),
                4
            ) AS repeat_rate
        FROM user_monthly
        GROUP BY 1, 2, 3;
        """
    )

    # 打印建库摘要
    print(f"DuckDB 数仓构建完成：{db_path}")
    for tbl in ["ods_orders", "dwd_order_item", "dws_sales_daily", "ads_user_retention"]:
        cnt = con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        print(f"  - {tbl:<20} : {cnt:>6} 行")

    # 验证埋入的 2026-10 华东家电 wx_mini 下滑剧情
    print("\n[剧情校验] 华东 × 家电 × wx_mini 按月趋势：")
    trend = con.execute(
        """
        SELECT
            order_month,
            ROUND(SUM(gmv), 0) AS gmv,
            ROUND(SUM(net_pay_amount), 0) AS net_pay,
            ROUND(SUM(refund_order_cnt) * 100.0 / NULLIF(SUM(total_order_cnt), 0), 1) AS refund_pct
        FROM dws_sales_daily
        WHERE region = '华东' AND category = '家电' AND channel = 'wx_mini'
        GROUP BY 1
        ORDER BY 1
        """
    ).fetchall()
    for m, gmv, net_pay, refund_pct in trend:
        print(f"  {m} | GMV={gmv:>9.0f} | 实付净额={net_pay:>9.0f} | 退款率={refund_pct:>4.1f}%")

    con.close()

    from data.init_rootcause_tables import add_rootcause_tables

    add_rootcause_tables(db_path)


if __name__ == "__main__":
    build_warehouse()
