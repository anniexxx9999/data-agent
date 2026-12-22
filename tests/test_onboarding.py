"""自动本体盘点（DuckDB + 任意 SQLite + 业务文档）单元测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from semantic.onboarding import discover_ontology_draft, write_ontology_draft

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_discover_ontology_on_duckdb_warehouse(tmp_path):
    draft = discover_ontology_draft(
        db_path=ROOT_DIR / "data/warehouse.duckdb",
        tables=["dwd_order_item", "dws_sales_daily", "dwd_customer_tickets"],
    )
    assert draft["status"] == "pending_human_confirmation"
    obj_names = {o["name"] for o in draft["objects"]}
    assert {"OrderItem", "SalesDaily", "CustomerTickets"} <= obj_names

    # 必须自动发现 dwd_customer_tickets -> dwd_order_item 的 order_id 高置信关联
    assert any(
        "order_id" in lk["join_keys"] and lk["sample_match_rate"] >= 0.90
        for lk in draft["links"]
    )

    # 必须识别出敏感列 user_phone / unit_cost / gross_profit
    sec_cols = {(s["table"], s["column"]) for s in draft["security_suggestions"]}
    assert ("dwd_order_item", "user_phone") in sec_cols
    assert ("dwd_order_item", "unit_cost") in sec_cols

    # 必须识别出金额列歧义组与 test 测试单提醒
    assert len(draft["ambiguity_suggestions"]) >= 1
    assert any(a["column"] == "order_status" for a in draft["data_hygiene_alerts"])

    out_file = write_ontology_draft(draft, tmp_path / "draft.yaml")
    assert out_file.exists()
    assert "pending_human_confirmation" in out_file.read_text(encoding="utf-8")


def test_discover_ontology_on_arbitrary_sqlite_with_doc(tmp_path):
    db_file = tmp_path / "shopify_sample.sqlite"
    con = sqlite3.connect(str(db_file))
    con.execute(
        "CREATE TABLE orders (order_id TEXT, dt TEXT, customer_email TEXT, total_amount REAL, net_pay REAL, channel TEXT)"
    )
    con.execute(
        "CREATE TABLE returns (return_id TEXT, order_id TEXT, refund_amount REAL, reason TEXT)"
    )
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("O1", "2026-10-01", "a@test.com", 120.0, 100.0, "shopify_web"),
            ("O2", "2026-10-02", "b@test.com", 200.0, 180.0, "ig_shop"),
        ],
    )
    con.execute("INSERT INTO returns VALUES ('R1', 'O1', 100.0, 'size_small')")
    con.commit()
    con.close()

    doc_file = tmp_path / "rules.md"
    doc_file.write_text("# 口径说明\norders 表的 net_pay 为实收金额，需扣除优惠。\n", encoding="utf-8")

    draft = discover_ontology_draft(db_path=db_file, doc_path=doc_file)
    assert draft["engine"] == "sqlite"
    assert len(draft["objects"]) == 2
    assert any("order_id" in lk["join_keys"] and lk["sample_match_rate"] == 1.0 for lk in draft["links"])
    assert any(s["column"] == "customer_email" and s["suggested_action"] == "mask" for s in draft["security_suggestions"])
    orders_obj = next(o for o in draft["objects"] if o["backing_table"] == "orders")
    assert any("net_pay" in h for h in orders_obj["doc_hints"])
