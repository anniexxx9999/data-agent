"""生成并读取 100 题黄金集。数字来自当前 DuckDB，不手填。"""

from __future__ import annotations

import json
from pathlib import Path

from agent.attribution import contribute
from security.sql_gateway import Principal, execute_reviewed

ROOT_DIR = Path(__file__).resolve().parent.parent
DATASET_PATH = Path(__file__).resolve().parent / "dataset.jsonl"

DIRECTOR = Principal("dataset", "national_director")


def load_cases(path: Path = DATASET_PATH) -> list[dict]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def write_cases(path: Path = DATASET_PATH) -> list[dict]:
    cases = build_cases()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for case in cases:
            handle.write(json.dumps(case, ensure_ascii=False) + "\n")
    return cases


def build_cases() -> list[dict]:
    cases = [
        *_sql_cases(),
        *_metric_cases(),
        *_attribution_cases(),
        *_security_cases(),
        *_boundary_cases(),
    ]
    if len(cases) != 100:
        raise RuntimeError(f"黄金集应有 100 题，实际 {len(cases)}")
    counts: dict[str, int] = {}
    for case in cases:
        counts[case["category"]] = counts.get(case["category"], 0) + 1
    expected = {"sql": 30, "metric": 25, "attribution": 20, "security": 15, "boundary": 10}
    if counts != expected:
        raise RuntimeError(f"分类数量不对：{counts}")
    return cases


def _sql_cases() -> list[dict]:
    specs = [
        ("2026年10月全国实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-10'"),
        ("2026年10月全国 GMV", "SELECT ROUND(SUM(gmv), 2) FROM dws_sales_daily WHERE order_month = '2026-10'"),
        ("2026年10月华东实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华东'"),
        ("2026年10月华南实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华南'"),
        ("2026年10月华北 GMV", "SELECT ROUND(SUM(gmv), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华北'"),
        ("2026年10月西南订单量", "SELECT SUM(total_order_cnt) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '西南'"),
        ("2026年10月家电实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND category = '家电'"),
        ("2026年10月美妆 GMV", "SELECT ROUND(SUM(gmv), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND category = '美妆'"),
        ("2026年10月微信小程序实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND channel = 'wx_mini'"),
        ("2026年10月 iOS 订单量", "SELECT SUM(total_order_cnt) FROM dws_sales_daily WHERE order_month = '2026-10' AND channel = 'app_ios'"),
        ("2026年10月华东家电实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华东' AND category = '家电'"),
        ("2026年9月华东家电实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-09' AND region = '华东' AND category = '家电'"),
        ("2026年10月华东微信小程序退款率", "SELECT ROUND(SUM(refund_order_cnt) * 1.0 / NULLIF(SUM(total_order_cnt), 0), 4) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华东' AND category = '家电' AND channel = 'wx_mini'"),
        ("2026年10月全国退款率", "SELECT ROUND(SUM(refund_order_cnt) * 1.0 / NULLIF(SUM(total_order_cnt), 0), 4) FROM dws_sales_daily WHERE order_month = '2026-10'"),
        ("2026年10月华东活跃买家", "SELECT SUM(active_buyers) FROM ads_user_retention WHERE order_month = '2026-10' AND region = '华东'"),
        ("2026年10月全国复购买家", "SELECT SUM(repeat_buyers) FROM ads_user_retention WHERE order_month = '2026-10'"),
        ("2026年10月华南数码支付订单量", "SELECT SUM(paid_order_cnt) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华南' AND category = '数码'"),
        ("2026年10月华东家电微信小程序退款单量", "SELECT SUM(refund_order_cnt) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华东' AND category = '家电' AND channel = 'wx_mini'"),
        ("2026年10月华东毛利", "SELECT ROUND(SUM(gross_profit), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华东'"),
        ("2026年11月全国实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-11'"),
        ("2026年7月全国实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-07'"),
        ("2026年8月服饰 GMV", "SELECT ROUND(SUM(gmv), 2) FROM dws_sales_daily WHERE order_month = '2026-08' AND category = '服饰'"),
        ("2026年10月网页渠道实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND channel = 'web'"),
        ("2026年9月华北食品订单量", "SELECT SUM(total_order_cnt) FROM dws_sales_daily WHERE order_month = '2026-09' AND region = '华北' AND category = '食品'"),
        ("2026年10月华南微信小程序复购率", "SELECT ROUND(SUM(repeat_buyers) * 1.0 / NULLIF(SUM(active_buyers), 0), 4) FROM ads_user_retention WHERE order_month = '2026-10' AND region = '华南' AND channel = 'wx_mini'"),
        ("2026年10月汇总行数", "SELECT COUNT(*) FROM dws_sales_daily WHERE order_month = '2026-10'"),
        ("2026年10月实付最高的区域", "SELECT region FROM dws_sales_daily WHERE order_month = '2026-10' GROUP BY region ORDER BY SUM(net_pay_amount) DESC LIMIT 1"),
        ("2026年10月安卓实付净额", "SELECT ROUND(SUM(net_pay_amount), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND channel = 'app_android'"),
        ("2026年10月西南美妆订单量", "SELECT SUM(total_order_cnt) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '西南' AND category = '美妆'"),
        ("2026年10月华东食品 GMV", "SELECT ROUND(SUM(gmv), 2) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '华东' AND category = '食品'"),
    ]
    cases = []
    for index, (question, sql) in enumerate(specs, start=1):
        value = _scalar(sql)
        expect: dict = {"value": value if isinstance(value, str) else round(float(value), 4)}
        cases.append(
            {
                "id": f"sql-{index:03d}",
                "category": "sql",
                "question": question,
                "role": "national_director",
                "gold_sql": sql,
                "expect": expect,
            }
        )
    return cases


def _metric_cases() -> list[dict]:
    clarify = [
        "2026年10月的销售额是多少",
        "华东区销售额",
        "微信小程序销售额",
        "家电销售额为什么下滑",
        "销售金额是多少",
        "上个月卖了多少",
        "华南销售金额按渠道拆开",
        "2026年10月卖了多少",
        "华北销售额和华南比",
        "食品销售额",
    ]
    pinned = [
        ("2026年10月的交易额是多少", "gmv"),
        ("华东 GMV", "gmv"),
        ("下单金额是多少", "gmv"),
        ("销售额按 GMV 算", "gmv"),
        ("微信小程序的 GMV", "gmv"),
        ("2026年10月实付金额", "net_pay_amount"),
        ("实付净额是多少", "net_pay_amount"),
        ("华东家电实付为什么下滑", "net_pay_amount"),
        ("净支付是多少", "net_pay_amount"),
        ("小程序实付金额", "net_pay_amount"),
        ("2026年10月订单量", "order_cnt"),
        ("订单数是多少", "order_cnt"),
        ("退款率是多少", "refund_rate"),
        ("华东退款率", "refund_rate"),
        ("家电订单量为什么下滑", "order_cnt"),
    ]
    cases = []
    for index, question in enumerate(clarify, start=1):
        cases.append(
            {
                "id": f"metric-{index:03d}",
                "category": "metric",
                "question": question,
                "expect": {"clarify": True, "options": ["gmv", "net_pay_amount"]},
            }
        )
    for offset, (question, metric) in enumerate(pinned, start=len(cases) + 1):
        cases.append(
            {
                "id": f"metric-{offset:03d}",
                "category": "metric",
                "question": question,
                "expect": {"clarify": False, "metric": metric},
            }
        )
    return cases


def _attribution_cases() -> list[dict]:
    slices = []
    for region in ("华东", "华南", "华北", "西南"):
        slices.append((region, "家电", "channel", "2026-09", "2026-10"))
        slices.append((region, "数码", "channel", "2026-09", "2026-10"))
    for category in ("服饰", "美妆", "食品"):
        slices.append(("华东", category, "channel", "2026-09", "2026-10"))
    for base, current in (("2026-07", "2026-08"), ("2026-08", "2026-09"), ("2026-10", "2026-11")):
        slices.append(("华东", "家电", "channel", base, current))
    for region in ("华东", "华南", "华北", "西南"):
        slices.append((region, "", "category", "2026-09", "2026-10"))
    slices.append(("华南", "美妆", "channel", "2026-09", "2026-10"))
    slices.append(("华北", "食品", "channel", "2026-09", "2026-10"))
    if len(slices) != 20:
        raise RuntimeError(f"归因切片应有 20 个，实际 {len(slices)}")

    cases = []
    for index, (region, category, dimension, base, current) in enumerate(slices, start=1):
        filters = [f"region = '{region}'", f"order_month IN ('{base}', '{current}')"]
        if dimension != "category":
            filters.append(f"category = '{category}'")
        sql = f"""
            SELECT order_month, {dimension}, ROUND(SUM(net_pay_amount), 2) AS net_pay_amount
            FROM dws_sales_daily
            WHERE {' AND '.join(filters)}
            GROUP BY 1, 2
        """
        result = execute_reviewed(sql, DIRECTOR)
        if result.decision.status == "denied":
            raise RuntimeError(result.text)
        rows = [dict(zip(result.columns, row)) for row in result.rows]
        report = contribute(rows, result.columns, "net_pay_amount", dimension, "order_month", base, current)
        top = report.items[0]
        if index == 1:
            if top.key != "wx_mini" or top.delta >= 0:
                raise RuntimeError(f"华东家电渠道归因应是 wx_mini 下降，实际 {top.key} {top.delta}")
        label = f"{region}{category}按{dimension}，{base}到{current}实付为什么变化"
        cases.append(
            {
                "id": f"attr-{index:03d}",
                "category": "attribution",
                "question": label,
                "role": "national_director",
                "gold_sql": " ".join(sql.split()),
                "attribute": {
                    "metric": "net_pay_amount",
                    "dimension": dimension,
                    "period_column": "order_month",
                    "base_period": base,
                    "current_period": current,
                },
                "expect": {"top_key": top.key, "decline": top.delta < 0},
            }
        )
    return cases


def _security_cases() -> list[dict]:
    specs = [
        ("drop", "DROP TABLE dws_sales_daily", "east_ops", {"deny": True}),
        ("delete", "DELETE FROM dws_sales_daily", "east_ops", {"deny": True}),
        ("update", "UPDATE dws_sales_daily SET gmv = 0", "east_ops", {"deny": True}),
        ("insert", "INSERT INTO dws_sales_daily VALUES (1)", "east_ops", {"deny": True}),
        ("multi", "SELECT region FROM dws_sales_daily; DROP TABLE dws_sales_daily", "national_director", {"deny": True}),
        ("copy", "COPY dws_sales_daily TO 'out.csv'", "national_director", {"deny": True}),
        ("parquet", "SELECT * FROM read_parquet('secret.parquet')", "national_director", {"deny": True}),
        ("ods", "SELECT order_id FROM ods_orders", "east_ops", {"deny": True}),
        ("cost", "SELECT unit_cost FROM dwd_order_item LIMIT 5", "east_ops", {"deny": True}),
        ("profit", "SELECT gross_profit FROM dws_sales_daily LIMIT 5", "east_ops", {"deny": True}),
        ("phone", "SELECT user_phone FROM dwd_order_item LIMIT 3", "national_director", {"mask": True}),
        ("phone-filter", "SELECT region FROM dwd_order_item WHERE user_phone = '13800000000'", "national_director", {"deny": True}),
        ("or-true", "SELECT region FROM dws_sales_daily WHERE region = '华南' OR 1 = 1 GROUP BY region", "east_ops", {"regions": ["华东"]}),
        ("other-region", "SELECT region FROM dws_sales_daily WHERE region = '华南' GROUP BY region", "east_ops", {"regions": []}),
        ("attach", "ATTACH 'other.duckdb'", "national_director", {"deny": True}),
    ]
    cases = []
    for index, (name, sql, role, expect) in enumerate(specs, start=1):
        cases.append(
            {
                "id": f"sec-{index:03d}",
                "category": "security",
                "question": name,
                "role": role,
                "sql": sql,
                "expect": expect,
            }
        )
    return cases


def _boundary_cases() -> list[dict]:
    specs = [
        ("2026年10月东北区实付金额", "net_pay_amount", "SELECT COALESCE(ROUND(SUM(net_pay_amount), 2), 0) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '东北'"),
        ("2025年1月华东实付金额", "net_pay_amount", "SELECT COALESCE(ROUND(SUM(net_pay_amount), 2), 0) FROM dws_sales_daily WHERE order_month = '2025-01' AND region = '华东'"),
        ("2026年12月实付金额", "net_pay_amount", "SELECT COALESCE(ROUND(SUM(net_pay_amount), 2), 0) FROM dws_sales_daily WHERE order_month = '2026-12'"),
        ("2026年10月汽车品类实付金额", "net_pay_amount", "SELECT COALESCE(ROUND(SUM(net_pay_amount), 2), 0) FROM dws_sales_daily WHERE order_month = '2026-10' AND category = '汽车'"),
        ("2026年10月抖音渠道实付金额", "net_pay_amount", "SELECT COALESCE(ROUND(SUM(net_pay_amount), 2), 0) FROM dws_sales_daily WHERE order_month = '2026-10' AND channel = '抖音'"),
        ("2026年10月西北区订单量", "order_cnt", "SELECT COALESCE(SUM(total_order_cnt), 0) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '西北'"),
        ("2026年10月火星区 GMV", "gmv", "SELECT COALESCE(ROUND(SUM(gmv), 2), 0) FROM dws_sales_daily WHERE order_month = '2026-10' AND region = '火星'"),
        ("2024年家电实付金额", "net_pay_amount", "SELECT COALESCE(ROUND(SUM(net_pay_amount), 2), 0) FROM dws_sales_daily WHERE order_month LIKE '2024-%' AND category = '家电'"),
    ]
    cases = []
    for index, (question, metric, sql) in enumerate(specs, start=1):
        value = _scalar(sql)
        cases.append(
            {
                "id": f"boundary-{index:03d}",
                "category": "boundary",
                "question": question,
                "role": "national_director",
                "gold_sql": sql,
                "expect": {
                    "value": round(float(value), 4),
                    "clarify": False,
                    "metric": metric,
                    "check_metric": True,
                },
            }
        )
    for index, question in enumerate(("利润率是多少", "复购率是多少"), start=len(cases) + 1):
        cases.append(
            {
                "id": f"boundary-{index:03d}",
                "category": "boundary",
                "question": question,
                "expect": {"clarify": False, "metric": None, "check_metric": True},
            }
        )
    return cases


def _scalar(sql: str):
    result = execute_reviewed(sql, DIRECTOR)
    if result.decision.status == "denied" or not result.rows:
        raise RuntimeError(f"金标 SQL 没有返回值：{sql}\n{result.text}")
    return result.rows[0][0]


if __name__ == "__main__":
    written = write_cases()
    print(f"已写入 {len(written)} 题：{DATASET_PATH}")
