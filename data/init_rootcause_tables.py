"""增量构建原因侧业务表（不改动原有 ods/dwd/dws/ads 4 张表的任何数据）：
1. dwd_change_events     : 内部业务变更事件流（换承运商、改活动、发版等）
2. dwd_customer_tickets  : 客服退款/客诉原声表（基于 dwd_order_item 真实 refunded 订单关联生成）
"""

from __future__ import annotations

import random
from pathlib import Path

import duckdb

DB_PATH = Path(__file__).resolve().parent / "warehouse.duckdb"


def add_rootcause_tables(db_path: Path = DB_PATH, seed: int = 202610) -> None:
    rng = random.Random(seed)
    con = duckdb.connect(str(db_path))

    # 1. 内部变更事件流（dwd_change_events）
    con.execute("DROP TABLE IF EXISTS dwd_change_events;")
    con.execute(
        """
        CREATE TABLE dwd_change_events (
            event_id    VARCHAR PRIMARY KEY,
            event_date  DATE,
            order_month VARCHAR,
            region      VARCHAR,
            category    VARCHAR,
            channel     VARCHAR,
            event_type  VARCHAR,
            summary     VARCHAR
        );
        """
    )
    events = [
        (
            "CHG-202610-01",
            "2026-10-02",
            "2026-10",
            "华东",
            "家电",
            "wx_mini",
            "logistics_switch",
            "华东 A 仓家电小程序订单临时切换至外包物流承运商 B，未加装防撞护角",
        ),
        (
            "CHG-202609-02",
            "2026-09-12",
            "2026-09",
            "华南",
            "数码",
            "app_ios",
            "promo_update",
            "华南数码 iOS 端上线满 2000 减 150 限时券",
        ),
        (
            "CHG-202611-03",
            "2026-11-01",
            "2026-11",
            "华东",
            "家电",
            "wx_mini",
            "logistics_rollback",
            "华东 A 仓切回原直营承运商并恢复双层防撞包装",
        ),
    ]
    con.executemany(
        "INSERT INTO dwd_change_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        events,
    )

    # 2. 客服客诉原声表（dwd_customer_tickets），基于真实 refunded 订单生成
    con.execute("DROP TABLE IF EXISTS dwd_customer_tickets;")
    con.execute(
        """
        CREATE TABLE dwd_customer_tickets (
            ticket_id      VARCHAR PRIMARY KEY,
            dt             DATE,
            order_month    VARCHAR,
            order_id       VARCHAR,
            region         VARCHAR,
            category       VARCHAR,
            channel        VARCHAR,
            user_phone     VARCHAR,
            issue_tag      VARCHAR,
            complaint_text VARCHAR
        );
        """
    )

    refunded_rows = con.execute(
        """
        SELECT order_id, dt, order_month, region, category, channel, user_phone
        FROM dwd_order_item
        WHERE order_status = 'refunded'
        ORDER BY dt, order_id
        """
    ).fetchall()

    normal_issues = [
        ("changed_mind", "用户拍错型号/不再需要，申请七天无理由退货"),
        ("delivery_delay", "反馈快递配送时效偏慢，未收货申请拦截退款"),
        ("price_match", "反馈活动后降价，协商不成申请退货退款"),
        ("spec_mismatch", "收货后觉得尺寸/颜色与预期不符，申请退货"),
    ]
    damage_texts = [
        "华东 A 仓外包物流派送外箱严重压损，开箱发现家电外壳凹陷，要求全额退款",
        "快递外箱破损无防撞护角，机器边角磕碰无法使用，小程序提交退货退款",
        "承运商 B 运输途中摔损导致内胆异响，买家拒收并投诉包装简陋",
    ]

    ticket_rows: list[tuple] = []
    for idx, (order_id, dt, order_month, region, category, channel, user_phone) in enumerate(
        refunded_rows, start=1
    ):
        is_target_incident = (
            order_month == "2026-10"
            and region == "华东"
            and category == "家电"
            and channel == "wx_mini"
        )
        if is_target_incident and rng.random() < 0.78:
            issue_tag = "logistics_damage"
            text = rng.choice(damage_texts)
        else:
            issue_tag, text = rng.choice(normal_issues)

        ticket_rows.append(
            (
                f"CS-{idx:05d}",
                dt,
                order_month,
                order_id,
                region,
                category,
                channel,
                user_phone,
                issue_tag,
                text,
            )
        )

    con.executemany(
        "INSERT INTO dwd_customer_tickets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ticket_rows,
    )

    print(f"原因侧表构建完成：{db_path}")
    for tbl in ("dwd_change_events", "dwd_customer_tickets"):
        cnt = con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        print(f"  - {tbl:<22} : {cnt:>5} 行")
    con.close()


if __name__ == "__main__":
    add_rootcause_tables()
