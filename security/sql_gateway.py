"""SQL 安全网关。

模型可以写 SQL，但不能决定自己是谁，也不能把 SQL 直接送进数仓。
每一条查询先过五道检查：只读语句、表列权限、行级改写、明细行数、审计。
行级条件包在子查询里，外层的 OR 1=1 去不掉这层过滤。
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import duckdb
import sqlglot
import yaml
from sqlglot import exp

ROOT_DIR = Path(__file__).resolve().parent.parent
POLICY_PATH = Path(__file__).resolve().parent / "policies.yaml"
_principal_var: ContextVar[Principal | None] = ContextVar("data_agent_principal", default=None)


@dataclass(frozen=True)
class Principal:
    user_id: str
    role: str


@dataclass
class Decision:
    status: str
    raw_sql: str
    sql: str | None
    role: str
    user_id: str
    policies: list[str] = field(default_factory=list)
    error_code: str | None = None
    message: str | None = None


@dataclass
class Execution:
    decision: Decision
    text: str
    row_count: int
    elapsed_ms: float
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)


def current_principal() -> Principal:
    found = _principal_var.get()
    if found is None:
        return Principal(user_id="anonymous", role="east_ops")
    return found


def set_principal(principal: Principal) -> Token:
    return _principal_var.set(principal)


def reset_principal(token: Token) -> None:
    _principal_var.reset(token)


@lru_cache(maxsize=1)
def load_policy() -> dict:
    return yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))


def resolve_role(role: str) -> str | None:
    policy = load_policy()
    raw = (role or "").strip()
    roles = policy["roles"]
    if raw in roles:
        return raw
    lowered = raw.lower()
    for role_id, spec in roles.items():
        names = [role_id, spec.get("display_name", ""), *spec.get("aliases", [])]
        if any(str(name).lower() == lowered for name in names):
            return role_id
    return None


def allowed_table_names(principal: Principal | None = None) -> list[str] | None:
    who = principal or current_principal()
    role_id = resolve_role(who.role)
    if role_id is None:
        return None
    return list(load_policy()["roles"][role_id]["tables"])


def column_visibility(table: str, column: str, principal: Principal | None = None) -> str:
    """返回 allow、mask 或 deny。角色不能访问这张表时也是 deny。"""
    who = principal or current_principal()
    role_id = resolve_role(who.role)
    if role_id is None:
        return "deny"
    allowed = {name.lower() for name in load_policy()["roles"][role_id]["tables"]}
    if table.lower() not in allowed:
        return "deny"
    return _column_action(role_id, column)


def describe_role(role: str) -> str:
    role_id = resolve_role(role)
    if role_id is None:
        return "当前角色无效。安全网关会拒绝查询。"
    spec = load_policy()["roles"][role_id]
    filters = spec.get("row_filters") or []
    if not filters:
        scope = "可以查看全部区域。"
    else:
        parts = [f"{item['column']} = '{item['value']}'" for item in filters]
        scope = "行级范围是 " + "，".join(parts) + "。"
    hidden = [
        name
        for name in load_policy()["sensitive_columns"]
        if _column_action(role_id, name) != "allow"
    ]
    hidden_text = "、".join(hidden) if hidden else "无"
    return (
        f"当前用户角色是{spec['display_name']}（{role_id}）。{scope}"
        f"受限列：{hidden_text}。行和列由安全网关改写，不要在 SQL 里尝试绕过。"
    )


def review_sql(sql: str, principal: Principal | None = None) -> Decision:
    who = principal or current_principal()
    raw = "" if sql is None else str(sql).strip()
    role_id = resolve_role(who.role)
    if role_id is None:
        return _deny(raw, who, "ROLE_UNKNOWN", f"未知角色：{who.role}")

    if not raw:
        return _deny(raw, who, "PARSE_ERROR", "SQL 为空。")

    try:
        statements = sqlglot.parse(raw, read="duckdb")
    except sqlglot.errors.SqlglotError as exc:
        return _deny(raw, who, "PARSE_ERROR", f"SQL 无法解析：{exc}")

    statements = [item for item in statements if item is not None]
    if len(statements) != 1:
        return _deny(
            raw,
            who,
            "MULTI_STATEMENT",
            "错误：仅允许执行 SELECT / WITH 只读查询语句。不能一次提交多条 SQL。",
        )

    statement = statements[0]
    if not isinstance(statement, (exp.Select, exp.SetOperation)):
        return _deny(
            raw,
            who,
            "READONLY_REQUIRED",
            "错误：仅允许执行 SELECT / WITH 只读查询语句。",
        )

    blocked = _blocked_node(statement)
    if blocked is not None:
        return _deny(
            raw,
            who,
            "READONLY_REQUIRED",
            f"错误：仅允许执行 SELECT / WITH 只读查询语句。检测到 {blocked}。",
        )

    policies: list[str] = ["readonly"]
    role_spec = load_policy()["roles"][role_id]
    allowed_tables = {name.lower() for name in role_spec["tables"]}
    cte_names = _cte_names(statement)

    for table in statement.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            return _deny(raw, who, "UNSUPPORTED_SOURCE", "只允许查询策略中列出的数仓表。")
        name = table.name.lower()
        if name in cte_names:
            continue
        if name not in allowed_tables:
            return _deny(
                raw,
                who,
                "TABLE_FORBIDDEN",
                f"角色 {role_spec['display_name']} 不能查询表 {table.name}。",
            )

    column_error = _reject_forbidden_columns(statement, role_id)
    if column_error is not None:
        code, message = column_error
        return _deny(raw, who, code, message)

    expanded = _expand_sensitive_stars(statement, role_id, policies)
    if isinstance(expanded, Decision):
        expanded.user_id = who.user_id
        expanded.role = role_id
        return expanded
    statement = expanded

    if _rewrite_phone_masks(statement):
        policies.append("mask:user_phone")

    if _apply_row_filters(statement, role_spec, cte_names):
        for item in role_spec.get("row_filters") or []:
            policies.append(f"rls:{item['column']}={item['value']}")

    if _apply_detail_limit(statement):
        policies.append(f"limit:{load_policy()['max_detail_rows']}")

    policies = list(dict.fromkeys(policies))
    rewritten = statement.sql(dialect="duckdb")
    changed = _normalize(rewritten) != _normalize(_parsed_sql(raw))
    return Decision(
        status="rewritten" if changed else "allowed",
        raw_sql=raw,
        sql=rewritten,
        role=role_id,
        user_id=who.user_id,
        policies=policies,
        message="查询已通过安全网关。",
    )


def execute_reviewed(
    sql: str,
    principal: Principal | None = None,
    *,
    db_path: Path | None = None,
    audit_path: Path | None = None,
) -> Execution:
    who = principal or current_principal()
    decision = review_sql(sql, who)
    if decision.status == "denied" or not decision.sql:
        text = decision.message or "SQL 被安全网关拒绝。"
        _audit(decision, status="denied", elapsed_ms=0, row_count=0, audit_path=audit_path)
        return Execution(decision, text, 0, 0)

    path = db_path or _db_path()
    timeout_s = float(load_policy()["statement_timeout_seconds"])
    started = time.perf_counter()
    con = duckdb.connect(str(path), read_only=True)
    timer = threading.Timer(timeout_s, con.interrupt)
    timer.start()
    try:
        cursor = con.execute(decision.sql)
        columns = [desc[0] for desc in cursor.description]
        rows = cursor.fetchmany(int(load_policy()["max_detail_rows"]))
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000
        interrupted = "interrupt" in type(exc).__name__.lower() or "interrupt" in str(exc).lower()
        code = "TIMEOUT" if interrupted else "EXEC_ERROR"
        message = (
            f"SQL 执行超时（>{timeout_s:g}s），已中断。"
            if interrupted
            else f"SQL 执行失败：{exc}\n请根据错误信息修正 SQL 后重试。\n改写后 SQL: {decision.sql}"
        )
        decision.status = "denied"
        decision.error_code = code
        decision.message = message
        _audit(decision, status=code.lower(), elapsed_ms=elapsed_ms, row_count=0, audit_path=audit_path)
        return Execution(decision, message, 0, elapsed_ms)
    finally:
        timer.cancel()
        con.close()

    elapsed_ms = (time.perf_counter() - started) * 1000
    text = _format_rows(columns, rows, decision)
    _audit(
        decision,
        status=decision.status,
        elapsed_ms=elapsed_ms,
        row_count=len(rows),
        audit_path=audit_path,
    )
    return Execution(decision, text, len(rows), elapsed_ms, columns, rows)


def _deny(raw: str, who: Principal, code: str, message: str) -> Decision:
    role = resolve_role(who.role) or who.role
    return Decision(
        status="denied",
        raw_sql=raw,
        sql=None,
        role=role,
        user_id=who.user_id,
        policies=[],
        error_code=code,
        message=message,
    )


def _blocked_node(statement: exp.Expression) -> str | None:
    banned = (
        exp.Insert,
        exp.Update,
        exp.Delete,
        exp.Drop,
        exp.Alter,
        exp.Command,
        exp.Create,
        exp.Copy,
        exp.Pragma,
        exp.Attach,
        exp.Merge,
    )
    found = statement.find(*banned)
    if found is None:
        return None
    return type(found).__name__.upper()


def _cte_names(statement: exp.Expression) -> set[str]:
    return {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE) if cte.alias_or_name}


def _column_action(role_id: str, column: str) -> str:
    spec = load_policy()["sensitive_columns"].get(column)
    if spec is None:
        return "allow"
    if role_id in set(spec.get("allow_roles") or []):
        return "allow"
    return spec["action"]


def _reject_forbidden_columns(statement: exp.Expression, role_id: str) -> tuple[str, str] | None:
    for column in statement.find_all(exp.Column):
        name = column.name.lower()
        action = _column_action(role_id, name)
        if action == "deny":
            return ("COLUMN_FORBIDDEN", f"当前角色不能查询列 {column.name}。")
        if action == "mask" and not _is_bare_select_column(column):
            return (
                "COLUMN_FILTER_FORBIDDEN",
                f"列 {column.name} 只能按脱敏结果返回，不能用于过滤、分组或拼接。",
            )
    return None


def _is_bare_select_column(column: exp.Column) -> bool:
    if column.find_ancestor(exp.Where, exp.Group, exp.Having, exp.Order, exp.Join):
        return False
    host = column.parent
    while host is not None and not isinstance(host, exp.Select):
        if isinstance(host, exp.Alias) and host.this is column:
            host = host.parent
            continue
        return False
    return isinstance(host, exp.Select)


def _expand_sensitive_stars(statement: exp.Expression, role_id: str, policies: list[str]) -> exp.Expression | Decision:
    """只展开直接来自数仓表的 SELECT *。子查询里的星号留给内层先处理。"""
    catalog = load_policy()["tables"]
    for select in reversed(list(statement.find_all(exp.Select))):
        if not any(isinstance(item, exp.Star) for item in select.expressions):
            continue
        sources = _direct_tables(select)
        if len(sources) != _direct_source_count(select):
            continue
        if not sources or not all(table.name.lower() in catalog for table in sources):
            continue
        if not any(_table_needs_projection(role_id, table.name) for table in sources):
            continue
        projected_by_table = {}
        for table in sources:
            qualifier = table.alias_or_name
            projected_by_table[qualifier.lower()] = _project_table(role_id, qualifier, table.name, policies)
        rewritten = []
        for expression in select.expressions:
            if not isinstance(expression, exp.Star):
                rewritten.append(expression)
                continue
            target = _star_qualifier(expression)
            if target is None:
                for columns in projected_by_table.values():
                    rewritten.extend(columns)
                continue
            columns = projected_by_table.get(target.lower())
            if columns is None:
                return _deny(
                    statement.sql(dialect="duckdb"),
                    current_principal(),
                    "STAR_UNRESOLVED",
                    "SELECT * 无法对应到当前角色可见的表。",
                )
            rewritten.extend(columns)
        if not rewritten:
            return _deny(
                statement.sql(dialect="duckdb"),
                current_principal(),
                "COLUMN_FORBIDDEN",
                "这张表没有当前角色可见的列。",
            )
        select.set("expressions", rewritten)
    return statement


def _project_table(role_id: str, qualifier: str, table_name: str, policies: list[str]) -> list[exp.Expression]:
    projected = []
    for column in load_policy()["tables"][table_name.lower()]["columns"]:
        action = _column_action(role_id, column)
        if action == "deny":
            policies.append(f"drop_column:{column}")
            continue
        projected.append(exp.column(column, table=qualifier))
    return projected


def _star_qualifier(star: exp.Star) -> str | None:
    table = star.args.get("table")
    if isinstance(table, exp.Identifier):
        return table.name
    if isinstance(star.this, exp.Identifier):
        return star.this.name
    return None


def _direct_tables(select: exp.Select) -> list[exp.Table]:
    tables: list[exp.Table] = []
    source = select.args.get("from_")
    if source is not None and isinstance(source.this, exp.Table) and isinstance(source.this.this, exp.Identifier):
        tables.append(source.this)
    for join in select.args.get("joins") or []:
        if isinstance(join.this, exp.Table) and isinstance(join.this.this, exp.Identifier):
            tables.append(join.this)
    return tables


def _direct_source_count(select: exp.Select) -> int:
    count = 1 if select.args.get("from_") is not None else 0
    count += len(select.args.get("joins") or [])
    return count


def _table_needs_projection(role_id: str, table_name: str) -> bool:
    columns = load_policy()["tables"].get(table_name.lower(), {}).get("columns", [])
    return any(_column_action(role_id, column) != "allow" for column in columns)


def _rewrite_phone_masks(statement: exp.Expression) -> bool:
    changed = False
    for select in statement.find_all(exp.Select):
        rewritten = []
        for expression in select.expressions:
            column = expression.this if isinstance(expression, exp.Alias) else expression
            if isinstance(column, exp.Column) and column.name.lower() == "user_phone":
                alias = expression.alias if isinstance(expression, exp.Alias) else "user_phone"
                rewritten.append(exp.alias_(_phone_mask(column), alias))
                changed = True
            else:
                rewritten.append(expression)
        select.set("expressions", rewritten)
    return changed


def _phone_mask(column: exp.Column) -> exp.Expression:
    return exp.func(
        "CONCAT",
        exp.func("LEFT", column.copy(), exp.Literal.number(3)),
        exp.Literal.string("****"),
        exp.func("RIGHT", column.copy(), exp.Literal.number(4)),
    )


def _apply_row_filters(statement: exp.Expression, role_spec: dict, cte_names: set[str]) -> bool:
    filters = []
    for item in role_spec.get("row_filters") or []:
        for table in item["tables"]:
            filters.append((table.lower(), item["column"], str(item["value"])))
    if not filters:
        return False
    wrapped = False

    def wrap(node: exp.Expression) -> exp.Expression:
        nonlocal wrapped
        if not isinstance(node, exp.Table) or not isinstance(node.this, exp.Identifier):
            return node
        name = node.name.lower()
        if name in cte_names:
            return node
        matched = [item for item in filters if item[0] == name]
        if not matched:
            return node
        alias = node.alias_or_name or node.name
        bare = node.copy()
        bare.set("alias", None)
        inner = exp.select("*").from_(bare)
        for _, column, value in matched:
            inner = inner.where(exp.EQ(this=exp.column(column), expression=exp.Literal.string(value)))
        wrapped = True
        return exp.Subquery(this=inner, alias=exp.to_identifier(alias))

    statement.transform(wrap, copy=False)
    return wrapped


def _apply_detail_limit(statement: exp.Expression) -> bool:
    if not _is_detail_query(statement):
        return False
    cap = int(load_policy()["max_detail_rows"])
    limit = statement.args.get("limit")
    if limit is None:
        statement.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
        return True
    current = _limit_value(limit)
    if current is not None and current > cap:
        limit.set("expression", exp.Literal.number(cap))
        return True
    return False


def _is_detail_query(statement: exp.Expression) -> bool:
    if isinstance(statement, exp.SetOperation):
        return True
    if not isinstance(statement, exp.Select) or statement.args.get("from_") is None:
        return False
    if statement.args.get("group"):
        return False
    return not any(expression.find(exp.AggFunc) for expression in statement.expressions)


def _limit_value(limit: exp.Limit) -> int | None:
    literal = limit.expression
    if isinstance(literal, exp.Literal) and literal.is_int:
        return int(literal.this)
    return None


def _parsed_sql(sql: str) -> str:
    try:
        return sqlglot.parse_one(sql, read="duckdb").sql(dialect="duckdb")
    except sqlglot.errors.SqlglotError:
        return sql


def _normalize(sql: str) -> str:
    return " ".join(sql.lower().split())


def _format_rows(columns: list[str], rows: list[tuple], decision: Decision) -> str:
    role_name = load_policy()["roles"][decision.role]["display_name"]
    policy_text = "、".join(decision.policies) if decision.policies else "readonly"
    header_note = f"执行成功（角色 {role_name}，策略 {policy_text}）"
    if not rows:
        return f"{header_note}，但返回 0 行。请检查过滤条件是否落在该角色可见的数据内。\n改写后 SQL: {decision.sql}"
    shown = rows[:30]
    header = " | ".join(columns)
    sep = " | ".join(["---"] * len(columns))
    body = "\n".join(" | ".join(str(value) for value in row) for row in shown)
    suffix = f"\n（返回 {len(rows)} 行，仅展示前 30 行）" if len(rows) > 30 else f"\n（共 {len(rows)} 行）"
    rewritten = ""
    if decision.status == "rewritten":
        rewritten = f"\n改写后 SQL: {decision.sql}"
    return f"{header_note}：\n{header}\n{sep}\n{body}{suffix}{rewritten}"


def _audit(
    decision: Decision,
    *,
    status: str,
    elapsed_ms: float,
    row_count: int,
    audit_path: Path | None,
) -> None:
    from time import time_ns

    from eval.observe import record_span

    record_span(
        "sql", time_ns() - int(elapsed_ms * 1_000_000),
        elapsed_ms=round(elapsed_ms, 3), status=status, row_count=row_count,
    )
    record = {
        "user_id": decision.user_id,
        "role": decision.role,
        "raw_sql": decision.raw_sql,
        "rewritten_sql": decision.sql,
        "policy_applied": decision.policies,
        "status": status,
        "error_code": decision.error_code,
        "elapsed_ms": round(elapsed_ms, 3),
        "row_count": row_count,
    }
    path = audit_path or _audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _audit_path() -> Path:
    configured = os.getenv("DATA_AGENT_AUDIT_PATH", "security/audit.jsonl").strip()
    path = Path(configured)
    return path if path.is_absolute() else ROOT_DIR / path


def _db_path() -> Path:
    configured = os.getenv("DUCKDB_PATH", "data/warehouse.duckdb").strip()
    path = Path(configured)
    return path if path.is_absolute() else ROOT_DIR / path
