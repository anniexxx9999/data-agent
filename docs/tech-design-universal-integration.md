# 技术方案：通用企业集成架构（Webhook 适配器 + 轻量状态写回 + MCP Server）

- **目标**：在不引入重型外部中间件的前提下，将现有 Data Agent 升级为具备**标准入口（MCP）+ 标准出口（Webhook）+ 通用状态闭环（Write-back）**的通用企业级架构。
- **核心约束**：
  1. **安全边界不变**：MCP 暴露的所有查询与诊断工具均绑定服务端配置的 `Principal`（`MCP_DEFAULT_ROLE` / `MCP_DEFAULT_USER_ID`），不信任调用方自由传入角色；MCP 端**仅允许生成待审批 Action 草稿，禁止绕过人工审批自动执行外部写操作**。
  2. **零新增第三方依赖**：Webhook 复用已安装的 `httpx`；MCP Server 基于 Python 标准库实现 MCP JSON-RPC 2.0 over `stdio`；状态写回复用现有 SQLite（`data/actions.db`）。
  3. **默认无外部副作用**：未配置 `ACTION_WEBHOOK_URL` 时自动回退 `MockTicketAdapter`，保证离线开发与 CI 100% 可复现。

---

## 1. 总体数据流

```mermaid
flowchart LR
    EXT["外部 AI 客户端<br/>(Claude / Cursor / n8n)"] -->|MCP JSON-RPC stdio| MCP["mcp_server.py<br/>(服务端绑定 Principal)"]
    WEB["Web UI / HTTP API"] --> API["app/server.py"]

    MCP --> DIAG["agent/diagnosis.py"]
    API --> DIAG
    MCP --> GW["security/sql_gateway.py"]
    DIAG --> GW

    DIAG <-->|检查在途状态防重| STATE[("object_states<br/>SQLite 状态表")]
    DIAG --> ENG["actions/engine.py"]
    API -->|/api/actions/*/confirm| ENG

    ENG -->|未配 URL| MOCK["MockTicketAdapter"]
    ENG -->|已配 URL| WH["WebhookActionAdapter<br/>(HMAC签名 + 重试)"]
    WH -->|HTTP POST JSON| OUT["钉钉 / 飞书 / Slack / Jira / n8n"]
    ENG -->|执行成功写回 IN_PROGRESS| STATE
```

---

## 2. 模块一：通用 Webhook 适配器（`actions/adapters.py`）

### 2.1 环境变量配置
- `ACTION_WEBHOOK_URL`：下游接收地址（为空时自动回退 `MockTicketAdapter`）。
- `ACTION_WEBHOOK_SECRET`：可选签名密钥；配置后自动计算 `X-Signature-256: sha256=<hex>` 请求头。
- `ACTION_WEBHOOK_TIMEOUT_SECONDS`：单次请求超时秒数（默认 `8`）。
- `ACTION_WEBHOOK_MAX_RETRIES`：网络/5xx 失败最大重试次数（默认 `2`）。

### 2.2 标准出站 JSON 契约
```json
{
  "event": "data_agent.action.confirmed",
  "draft_id": "act_xxxxxxxxxx",
  "idempotency_key": "<sha256>",
  "action_name": "open_refund_investigation",
  "label": "发起渠道退款异常排查工单",
  "target_slice": {
    "order_month": "2026-10",
    "region": "华东",
    "category": "家电",
    "channel": "wx_mini"
  },
  "evidence": {
    "net_pay_delta": -83547.85,
    "refund_rate_base": 0.0385,
    "refund_rate_current": 0.25,
    "refund_rate_delta": 0.2115
  },
  "operator_note": "请供应链核查华东仓包装",
  "confirmed_at": "2026-12-22T11:36:00"
}
```
- **回执解析**：若下游返回 JSON 包含 `ticket_id` 或 `id`（非空字符串），直接作为 `external_ticket_id`；否则生成确定性回执号 `WHK-<idempotency_key[:8]>`。

---

## 3. 模块二：轻量业务对象状态写回（`actions/store.py` + `actions/engine.py` + `agent/diagnosis.py`）

### 3.1 SQLite 状态表（`object_states`）
```sql
CREATE TABLE IF NOT EXISTS object_states (
    slice_key TEXT PRIMARY KEY,
    object_type TEXT NOT NULL,
    target_slice_json TEXT NOT NULL,
    status TEXT NOT NULL,           -- IN_PROGRESS | RESOLVED
    action_name TEXT NOT NULL,
    draft_id TEXT NOT NULL,
    external_ticket_id TEXT,
    updated_by TEXT NOT NULL,
    role TEXT NOT NULL,
    note TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);
```
- `slice_key` 规范化生成：`order_month=...|region=...|category=...|channel=...`（跨会话唯一标识同一个业务切片）。

### 3.2 闭环交互规则
1. **写回**：`confirm_action()` 执行成功后，立即调用 `store.upsert_object_state(..., status="IN_PROGRESS")`，并记入 `action_audit.jsonl`。
2. **在途感知（防跨会话重复建单）**：
   - `evaluate_and_create_draft()` 与 `run_cross_object_diagnosis()` 在创建新草稿前，先查 `store.get_object_state(slice_key)`。
   - 若该切片已处于 `IN_PROGRESS` 状态：**不再生成新的待审批草稿**，而是在诊断报告中明确提示“该切片已处于处置中（关联工单 `TKT-XXXX`），无需重复建单”。
3. **结单回写**：提供 `resolve_object_state(slice_key, user_id, role, note)` 及接口 `POST /api/objects/states/resolve`，外部工单关闭后可将状态置为 `RESOLVED`，之后若再次出现新异常可重新触发建单。
4. **查询 API（[app/server.py](../app/server.py)）**：
   - `GET /api/actions?role=...&limit=20`：按角色行级权限过滤返回最近 Action 草稿与执行记录。
   - `GET /api/objects/states?role=...`：按角色行级权限过滤返回业务对象在途/已解决状态。
   - `POST /api/objects/states/resolve`：按角色权限校验后将指定切片标记为 `RESOLVED`。

---

## 4. 模块三：标准 MCP Server（`mcp_server.py`）

### 4.1 协议与运行方式
- 采用 MCP JSON-RPC 2.0 over `stdio`（支持 `initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`）。
- 启动命令：`uv run python mcp_server.py`（可直接配置到 Claude Desktop / Cursor / n8n MCP Client）。

### 4.2 暴露的 4 个受控工具
| 工具名 | 说明 | 安全边界 |
| :--- | :--- | :--- |
| `get_ontology_overview` | 返回语义层指标、业务对象、关系及 Action 声明 | 只读 |
| `query_warehouse` | 通过 `security.sql_gateway.execute_reviewed` 执行只读 SQL | 强制绑定 `MCP_DEFAULT_ROLE` 的行列级权限 |
| `diagnose_metric_change` | 执行 `SalesSnapshot → Order → UserCohort` 跨对象诊断并评估待审批草稿 | 强制走安全网关；仅生成草稿，不自动执行写操作 |
| `list_action_states` | 查询当前角色可见的在途对象状态与近期 Action 记录 | 按 `MCP_DEFAULT_ROLE` 行级过滤 |

---

## 5. 验收测试清单（`tests/test_universal_integration.py`）
1. `WebhookActionAdapter`：验证标准 JSON 出站、HMAC-SHA256 签名头、回执 `ticket_id` 解析、5xx 自动重试、以及未配置 URL 时自动回退 `MockTicketAdapter`。
2. 状态写回与跨会话防重：会话 A 确认建单后写入 `IN_PROGRESS` → 会话 B 再诊断同一切片不再生成重复草稿并提示在途工单号 → 调用 `resolve` 后可重新触发新草稿。
3. API 权限过滤：`east_ops` 调用 `GET /api/actions` 和 `GET /api/objects/states` 时只能看到 `region=华东` 的记录，无法看到或结单 `华南` 记录。
4. MCP Server：通过 JSON-RPC 请求直接测试 `initialize`、`tools/list`、`tools/call`（涵盖 `get_ontology_overview`、`query_warehouse` 权限拦截、`diagnose_metric_change`、`list_action_states`）。
