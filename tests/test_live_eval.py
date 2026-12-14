import duckdb

from eval.live import ROOT, business_checks, gold, replay


def test_replay_accepts_reference_month_only_when_all_reported_months_match():
    with duckdb.connect(str(ROOT / "data/warehouse.duckdb"), read_only=True) as db:
        expected = gold(db, "gmv", "2026-09", None, None)
        sql = """
            SELECT order_month, SUM(gmv) AS gmv
            FROM dws_sales_daily
            WHERE channel = 'wx_mini' AND order_month IN ('2026-09', '2026-10')
            GROUP BY order_month
        """
        assert replay(db, sql, "gmv", "2026-09", None, None, expected)
        wrong_reference = sql.replace(
            "SUM(gmv)", "SUM(gmv) + CASE WHEN order_month = '2026-10' THEN 100 ELSE 0 END"
        )
        assert not replay(db, wrong_reference, "gmv", "2026-09", None, None, expected)


def test_channel_business_checks_detect_omission_and_unsupported_cause():
    with duckdb.connect(str(ROOT / "data/warehouse.duckdb"), read_only=True) as db:
        expected = gold(db, "net_pay_amount", None, "华东", "channel")

    bad = "微信小程序下降83,547.85元，其他渠道都在增长。退款增加导致了销售额下滑。"
    checks, notes = business_checks(expected, bad)
    assert not any(checks.values())
    assert any("app_android" in note for note in notes)

    contradicted = bad + "\n| app_android | -7,407.76 |"
    checks, _ = business_checks(expected, contradicted)
    assert checks["下滑渠道均列出"]
    assert not checks["无渠道方向矛盾"]

    good = (
        "微信小程序下降83,547.85元，安卓下降7,407.76元。"
        "退款增加与下滑同期出现，现有汇总不足以确认因果。"
        "可进一步排查是否是商品质量导致退款。"
    )
    checks, notes = business_checks(expected, good)
    assert all(checks.values())
    assert not notes
