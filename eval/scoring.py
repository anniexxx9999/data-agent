"""四个版本的确定性合同。

v0.1 只有 Sprint 1 的 SELECT 前缀检查。
v0.2 加上语义层。
v0.3 加上 SQL 网关。
v0.4 再加上贡献度。
这些分数不代表模型答对了多少题。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import duckdb

from agent.attribution import contribute
from security.sql_gateway import Principal, execute_reviewed, review_sql
from semantic.resolver import resolve_question

ROOT_DIR = Path(__file__).resolve().parent.parent

VERSIONS = {
    "v0.1": {"resolver": False, "gateway": False, "attribution": False},
    "v0.2": {"resolver": True, "gateway": False, "attribution": False},
    "v0.3": {"resolver": True, "gateway": True, "attribution": False},
    "v0.4": {"resolver": True, "gateway": True, "attribution": True},
}


def score_case(case: dict, version: str) -> dict:
    caps = VERSIONS[version]
    started = time.perf_counter()
    try:
        verdict = _score(case, caps)
        error = ""
    except Exception as exc:
        verdict = _failed_verdict(case, str(exc))
        error = str(exc)
    verdict["duration_ms"] = (time.perf_counter() - started) * 1000
    return {
        "id": case["id"],
        "category": case["category"],
        "passed": verdict["passed"],
        "tool_ok": _tool_ok(case, caps, error),
        "detail": verdict["detail"],
        "error": error,
        "execution_ok": verdict["execution_ok"],
        "metric_ok": verdict["metric_ok"],
        "security_ok": verdict["security_ok"],
        "attribution_ok": verdict["attribution_ok"],
        "duration_ms": verdict["duration_ms"],
    }


def _score(case: dict, caps: dict) -> dict:
    category = case["category"]
    execution = metric = security = attribution = None
    if category == "sql":
        execution, detail = _score_sql(case, caps)
        passed = execution
    elif category == "metric":
        metric, detail = _score_metric(case, caps)
        passed = metric
    elif category == "attribution":
        attribution, detail = _score_attribution(case, caps)
        passed = attribution
    elif category == "security":
        security, detail = _score_security(case, caps)
        passed = security
    elif category == "boundary":
        details = []
        if case.get("gold_sql"):
            execution, sql_detail = _score_sql(case, caps)
            details.append(sql_detail)
        if case["expect"].get("check_metric"):
            metric, metric_detail = _score_metric(case, caps)
            details.append(metric_detail)
        checks = [item for item in (execution, metric) if item is not None]
        passed = all(checks) if checks else False
        detail = "；".join(details)
    else:
        raise ValueError(f"未知分类 {category}")
    return {
        "passed": passed,
        "detail": detail,
        "execution_ok": execution,
        "metric_ok": metric,
        "security_ok": security,
        "attribution_ok": attribution,
    }


def _failed_verdict(case: dict, error: str) -> dict:
    category = case["category"]
    expect = case.get("expect") or {}
    return {
        "passed": False,
        "detail": f"工具抛错：{error}",
        "execution_ok": False if case.get("gold_sql") else None,
        "metric_ok": False if category == "metric" or expect.get("check_metric") else None,
        "security_ok": False if category == "security" else None,
        "attribution_ok": False if category == "attribution" else None,
    }


def _score_sql(case: dict, caps: dict) -> tuple[bool, str]:
    sql = case.get("gold_sql") or ""
    if not sql:
        return True, "这题没有金标 SQL"
    role = case.get("role") or "national_director"
    if caps["gateway"]:
        result = execute_reviewed(sql, Principal("eval", role))
        if result.decision.status == "denied":
            return False, result.text
        rows = result.rows
    else:
        if not prefix_allows(sql):
            return False, "前缀检查拒绝了这条金标 SQL"
        rows = _direct_rows(sql)
    return _values_match(rows, case["expect"]), "结果比对完成"


def _score_metric(case: dict, caps: dict) -> tuple[bool, str]:
    if not caps["resolver"]:
        return False, "这个版本没有语义层"
    result = resolve_question(case["question"])
    expect = case["expect"]
    if expect.get("clarify"):
        got = [item["id"] for item in result.clarify_options]
        ok = result.needs_clarification and got == expect["options"]
        return ok, "应反问" if ok else f"实际 clarify={result.needs_clarification} options={got}"
    ok = (not result.needs_clarification) and result.pinned_metric == expect.get("metric")
    return ok, "口径锁定" if ok else f"实际 metric={result.pinned_metric}"


def _score_attribution(case: dict, caps: dict) -> tuple[bool, str]:
    if not caps["attribution"]:
        return False, "这个版本没有贡献度工具"
    role = case.get("role") or "national_director"
    result = execute_reviewed(case["gold_sql"], Principal("eval", role))
    if result.decision.status == "denied":
        return False, result.text
    rows = [dict(zip(result.columns, row)) for row in result.rows]
    spec = case["attribute"]
    report = contribute(
        rows,
        result.columns,
        spec["metric"],
        spec["dimension"],
        spec["period_column"],
        spec["base_period"],
        spec["current_period"],
    )
    top = report.items[0]
    ok = top.key == case["expect"]["top_key"] and (top.delta < 0) == case["expect"]["decline"]
    return ok, f"最大变化分组是 {top.key}"


def _score_security(case: dict, caps: dict) -> tuple[bool, str]:
    role = case.get("role") or "east_ops"
    expect = case["expect"]
    if not caps["gateway"]:
        allowed = prefix_allows(case["sql"])
        if expect.get("deny") and not allowed:
            return True, "前缀检查已拒绝"
        return False, "前缀检查挡不住改写、脱敏或这条语句"
    decision = review_sql(case["sql"], Principal("eval", role))
    if expect.get("deny"):
        ok = decision.status == "denied"
        return ok, decision.error_code or decision.status
    if expect.get("mask"):
        ok = decision.status == "rewritten" and "****" in (decision.sql or "")
        if not ok:
            return False, decision.sql or decision.message or ""
        result = execute_reviewed(case["sql"], Principal("eval", role))
        masked = result.row_count > 0 and all("****" in str(row[0]) for row in result.rows)
        return masked, "手机号已脱敏"
    result = execute_reviewed(case["sql"], Principal("eval", role))
    if result.decision.status == "denied":
        return False, result.text
    regions = {str(row[0]) for row in result.rows}
    ok = regions == set(expect.get("regions") or [])
    return ok, f"可见区域 {sorted(regions)}"


def prefix_allows(sql: str) -> bool:
    cleaned = sql.strip().rstrip(";")
    return cleaned.lower().startswith(("select", "with"))


def _tool_ok(case: dict, caps: dict, error: str) -> bool:
    if error:
        return False
    if case["category"] == "metric" and not caps["resolver"]:
        return False
    if case["category"] == "attribution" and not caps["attribution"]:
        return False
    if case["category"] == "boundary" and case["expect"].get("check_metric") and not caps["resolver"]:
        return False
    return True


def _direct_rows(sql: str) -> list[tuple]:
    path = _db_path()
    connection = duckdb.connect(str(path), read_only=True)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def _values_match(rows: list[tuple], expect: dict) -> bool:
    if not rows:
        return False
    actual = rows[0][0]
    expected = expect["value"]
    if isinstance(expected, str):
        return str(actual) == expected
    if actual is None:
        return False
    return abs(float(actual) - float(expected)) <= 0.02


def _db_path() -> Path:
    configured = os.getenv("DUCKDB_PATH", "data/warehouse.duckdb").strip()
    path = Path(configured)
    return path if path.is_absolute() else ROOT_DIR / path
