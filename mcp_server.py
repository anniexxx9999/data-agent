"""标准 MCP（Model Context Protocol）stdio Server（JSON-RPC 2.0，零额外第三方依赖）。

对外暴露 4 个受控工具（角色强制由服务端环境变量 MCP_DEFAULT_ROLE / MCP_DEFAULT_USER_ID 绑定，
绝不信任调用方自由传入角色；MCP 端仅允许只读查询与生成待审批草稿，禁止绕过审批自动执行写操作）：
1. get_ontology_overview  - 查看语义层指标、业务对象关系与动作声明
2. query_warehouse        - 经由 sqlglot 安全网关执行只读 SQL
3. diagnose_metric_change - 执行跨对象下滑诊断并感知在途状态/生成待审批草稿
4. list_action_states     - 查看当前角色可见的在途对象状态与近期动作记录

启动方式：
  uv run python mcp_server.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from actions.engine import list_actions_for_role, list_object_states_for_role
from agent.diagnosis import run_cross_object_diagnosis
from agent.frames import reset_session, set_session
from security.sql_gateway import Principal, execute_reviewed, reset_principal, set_principal
from semantic.ontology import load_ontology
from semantic.resolver import load_catalog

SERVER_INFO = {"name": "enterprise-data-agent-mcp", "version": "1.0.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "get_ontology_overview",
        "description": "获取企业问数语义层指标、业务对象（Objects）、关联关系（Links）与受控动作声明。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "query_warehouse",
        "description": "经由 sqlglot 安全网关执行只读 SELECT SQL（强制应用服务端绑定角色的行列级权限与脱敏策略）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "DuckDB 方言的只读 SELECT / WITH 查询语句"}
            },
            "required": ["sql"],
            "additionalProperties": False,
        },
    },
    {
        "name": "diagnose_metric_change",
        "description": "按业务本体关系图执行跨对象下滑诊断（SalesSnapshot -> Order -> UserCohort），感知在途工单状态并在满足阈值时生成待人工确认的 Action 草稿。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "metric": {"type": "string", "enum": ["net_pay_amount", "gmv"], "default": "net_pay_amount"},
                "base_period": {"type": "string", "description": "对比期 YYYY-MM，如 2026-09"},
                "current_period": {"type": "string", "description": "当前期 YYYY-MM，如 2026-10"},
                "dimension": {"type": "string", "enum": ["channel", "category", "region"], "default": "channel"},
                "region": {"type": "string", "description": "可选区域过滤，如 华东"},
                "category": {"type": "string", "description": "可选品类过滤，如 家电"},
                "session_id": {"type": "string", "description": "可选会话 ID，用于幂等草稿关联"},
            },
            "required": ["base_period", "current_period"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_action_states",
        "description": "列出当前角色权限范围内的在途业务对象状态（Write-back）与近期受控 Action 记录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}
            },
            "additionalProperties": False,
        },
    },
]


def _server_principal() -> Principal:
    role = os.getenv("MCP_DEFAULT_ROLE", "east_ops").strip() or "east_ops"
    user_id = os.getenv("MCP_DEFAULT_USER_ID", "mcp.client").strip() or "mcp.client"
    return Principal(user_id=user_id, role=role)


def _call_tool(name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
    who = _server_principal()
    if name == "get_ontology_overview":
        ont = load_ontology()
        cat = load_catalog()
        metrics_lines = [
            f"- {m.name}（{m.label}）：{m.expr} —— {m.description}"
            for m in cat.metrics.values()
        ]
        text = "## 指标口径\n" + "\n".join(metrics_lines) + "\n\n" + ont.render_summary()
        return text, False

    if name == "query_warehouse":
        sql = str(arguments.get("sql") or "").strip()
        if not sql:
            return "错误：缺少 sql 参数。", True
        execution = execute_reviewed(sql, who)
        is_err = execution.decision.status == "denied"
        return execution.text, is_err

    if name == "diagnose_metric_change":
        base_period = str(arguments.get("base_period") or "").strip()
        current_period = str(arguments.get("current_period") or "").strip()
        metric = str(arguments.get("metric") or "net_pay_amount").strip()
        dimension = str(arguments.get("dimension") or "channel").strip()
        region = arguments.get("region")
        category = arguments.get("category")
        session_id = str(arguments.get("session_id") or "mcp-session").strip()
        p_token = set_principal(who)
        s_token = set_session(session_id)
        try:
            report = run_cross_object_diagnosis(
                metric=metric,
                base_period=base_period,
                current_period=current_period,
                dimension=dimension,
                region=region,
                category=category,
            )
            return report, False
        finally:
            reset_session(s_token)
            reset_principal(p_token)

    if name == "list_action_states":
        limit = int(arguments.get("limit") or 20)
        payload = {
            "role": who.role,
            "object_states": list_object_states_for_role(who.role, limit=limit),
            "recent_actions": list_actions_for_role(who.role, limit=limit),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2), False

    return f"未知工具：{name}", True


def handle_jsonrpc_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """处理单条 MCP JSON-RPC 2.0 消息；通知类消息返回 None。"""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOL_DEFINITIONS}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "arguments must be an object"},
            }
        text, is_error = _call_tool(tool_name, arguments)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": is_error,
            },
        }

    if msg_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        response = handle_jsonrpc_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
