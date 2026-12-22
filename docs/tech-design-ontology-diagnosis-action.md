# 技术方案：轻量业务本体（Object-Link）+ 跨对象诊断与受控 Action 闭环

- **对应 PRD**：[prd-ontology-diagnosis-action.md](prd-ontology-diagnosis-action.md)
- **适用仓库**：`enterprise-data-agent`
- **设计原则**：
  1. **信任边界不退让**：Action 的触发判定与证据参数**只读后端真实查询结果快照（Evidence Snapshot）**，绝不采信 LLM 生成的自由文本数字（沿用 [agent/frames.py](../agent/frames.py) 的隔离思想）。
  2. **所有查询必过网关**：跨对象下钻（`SalesSnapshot → Order → UserCohort`）的所有 SQL 必须经由现有 [security/sql_gateway.py](../security/sql_gateway.py) 执行，天然继承行列级权限与审计。
  3. **复合工具压低成本**：将三步跨对象诊断封装为确定性复合工具 `diagnose_metric_change`，避免 LLM 反复试错拉爆延迟与 Token。

---

## 1. 总体架构与增量边界

```mermaid
flowchart TD
    UI["Web UI / FastAPI<br/>(/api/ask, /api/actions/*)"] --> SVC["app/service.py"]
    SVC --> GRAPH["agent/graph.py (LangGraph)"]

    subgraph EXISTING["现有底座（复用）"]
        RES["semantic/resolver.py<br/>(metrics.yaml)"]
        GW["security/sql_gateway.py<br/>(policies.yaml)"]
        ATTR["agent/attribution.py"]
        FRM["agent/frames.py"]
        DB[("DuckDB 数仓")]
        OBS["eval/observe.py<br/>(Local Trace / Langfuse)"]
    end

    subgraph NEW["本期新增模块"]
        ONT["semantic/ontology.py<br/>(ontology.yaml)"]
        DIAG["agent/diagnosis.py<br/>(跨对象复合诊断工具)"]
        ACT_ENG["actions/engine.py<br/>(规则评估 + 权限校验 + 幂等)"]
        ACT_STORE["actions/store.py<br/>(Draft 状态机 + SQLite/JSONL 审计)"]
        ACT_ADP["actions/adapters.py<br/>(Mock / Webhook 适配器)"]
    end

    GRAPH --> RES
    GRAPH --> ONT
    GRAPH --> DIAG
    DIAG --> ONT
    DIAG --> GW
    DIAG --> ATTR
    DIAG --> FRM
    GW --> DB

    DIAG --> ACT_ENG
    ACT_ENG --> FRM
    ACT_ENG --> ACT_STORE
    UI -->|/api/actions/draft_id/confirm| ACT_ENG
    ACT_ENG --> ACT_ADP
    ACT_ENG -.-> OBS
```

---

## 2. 目录与模块变更清单

| 文件路径 | 变更类型 | 职责说明 |
| :--- | :--- | :--- |
| `semantic/ontology.yaml` | 已有（已落盘） | 声明 `Objects`、`Links`、`diagnostic_rules`、`actions` |
| `semantic/ontology.py` | 已有（已落盘） | 加载本体、BFS 最短关联路径 `find_join_path`、诊断规则查询 |
| `semantic/validator.py` | 新增 | 启动/CI 校验 `ontology.yaml`、`metrics.yaml`、`policies.yaml` 表/列/指标一致性 |
| `agent/diagnosis.py` | 新增 | 确定性跨对象复合诊断工具 `diagnose_metric_change`（按本体链路依次查 3 对象 + 输出 `EvidenceSnapshot`） |
| `agent/frames.py` | 扩展 | 在保留 `Frame` 基础上增加 `EvidenceSnapshot` 存取（供 Action 规则引擎只读消费） |
| `agent/state.py` | 扩展 | `DataAgentState` 新增 `ontology_brief`、`pending_action_draft_id` |
| `agent/graph.py` | 扩展 | `resolve_node` 注入本体诊断提示；注册 `diagnose_metric_change` 工具；绑定会话后透出 `action_draft` |
| `actions/models.py` | 新增 | `ActionDraft`、`ActionAuditRecord`、`ActionStatus` 强类型定义（Pydantic/dataclass） |
| `actions/store.py` | 新增 | Draft 持久化与幂等锁（v0 用本地 SQLite `data/actions.db` + `security/action_audit.jsonl`） |
| `actions/adapters.py` | 新增 | 外部执行器接口 `ActionAdapter`，v0 提供 `MockTicketAdapter`，v1 扩展 `WebhookTicketAdapter` |
| `actions/engine.py` | 新增 | 前置条件判定、角色范围二次校验、草稿生成、人工确认执行、驳回与回查 |
| `app/server.py` / `app/service.py` | 扩展 | `/api/ask` 返回可选 `action_draft`；新增 `/api/actions/{draft_id}/confirm`、`/reject`、`GET` 接口 |

---

## 3. 核心模块详细设计

### 3.1 本体一致性校验（`semantic/validator.py`）
在应用启动与 CI（`pytest`）中强制运行 `validate_semantic_consistency()`：
1. `ontology.yaml` 中每个 `object.backing_table` 必须在 `policies.yaml` 的 `tables` 中存在。
2. `SalesSnapshot.metrics` 必须与 `metrics.yaml` 中声明的指标集合一致。
3. 每条 `link.join_keys` 必须同时存在于 `source` 和 `target` 对应物理表的列清单中。
4. 每个 `action.target_object` 必须已在 `objects` 中注册，且 `execution_mode` 在允许白名单内（v0 仅允许 `human_approval_required`）。

---

### 3.2 跨对象复合诊断工具（`agent/diagnosis.py`）

为解决多步下钻导致 LLM 来回调用 10 次、耗时 18s+ 的问题，封装单一工具 `diagnose_metric_change`：

```python
def diagnose_metric_change(
    metric: str,            # 例如 "net_pay_amount"
    base_period: str,       # 例如 "2026-09"
    current_period: str,    # 例如 "2026-10"
    dimension: str = "channel",
    region: str | None = None,
    category: str | None = None,
) -> str: ...
```

**内部确定性执行 3 步（每步 SQL 均通过 `security.sql_gateway.execute_readonly` 执行）：**
1. **Step 1 — `SalesSnapshot`（`dws_sales_daily`）**：
   - 查询 `base_period` 与 `current_period` 按 `dimension` 分组的 `net_pay_amount`、`gmv`、`total_order_cnt`、`refund_order_cnt`。
   - 调用现有 `agent.attribution.contribute()` 计算净变化贡献度，锁定最大下滑切片（例如 `region=华东, category=家电, channel=wx_mini`）。
2. **Step 2 — `Order`（`dwd_order_item`）**：
   - 通过 `ontology.find_join_path("SalesSnapshot", "Order")` 获取标准关联键，下钻 Top 下滑切片的明细聚合：对比两期 `paid` / `refunded` / `cancelled` 订单数、退款率变化（`refund_rate_delta`）、平均客单价与折扣率变化。
   - **降级处理**：若当前角色无权查 `dwd_order_item` 或触发超时，记录 `order_check_status = "restricted"`，继续输出已完成层级并强制附加 `guardrail` 警示。
3. **Step 3 — `UserCohort`（`ads_user_retention`）**：
   - 通过 `ontology.find_join_path("SalesSnapshot", "UserCohort")` 获取 `order_month, region, channel` 关联键，对比两期 `active_buyers` 与 `repeat_rate`。
4. **防篡改证据落盘**：
   - 将 3 步真实数值、所用 SQL、网关审计 ID 封装为不可变 `EvidenceSnapshot` 写入 `agent/frames.py`（按 `session_id` 索引），并同步调用 `actions.engine.evaluate_and_create_draft(session_id, principal, snapshot)`。

---

### 3.3 受控 Action 状态机与安全设计（`actions/`）

#### 状态流转
```text
                   ┌──(用户驳回)──> REJECTED
[满足前置条件] ──> PENDING_APPROVAL
                   └──(用户确认)──> EXECUTING ──(成功)──> EXECUTED (回写 external_ticket_id)
                                        └───────(失败)──> FAILED   (保留草稿，支持重试/复制)
```

#### 四重硬护栏（全部在代码层实现）
1. **防 Prompt 注入伪造前提**：
   - `evaluate_and_create_draft()` 只接受 `EvidenceSnapshot`（由后端真实 SQL 结果构造），不接受 LLM 传入的任意数值参数。
   - 规则判定：`refund_rate_delta >= 0.10`（环比上升 ≥ 10pp）且 `net_pay_delta < 0`。
2. **角色范围二次校验**：
   - 确认执行时，再次校验当前请求 `Principal` 的 `role` 是否匹配草稿创建时的 `role` 且目标 `region` 落在 `policies.yaml` 允许的行级过滤范围内（如 `east_ops` 不可确认 `华南` 草稿）。
3. **幂等防重**：
   - 幂等键：`idempotency_key = sha256(f"{session_id}|{action_name}|{order_month}|{region}|{category}|{channel}")`。
   - 对同一幂等键已处于 `EXECUTED` 状态的草稿，重复点击确认直接返回既有 `external_ticket_id`，绝不重复建单。
4. **不可抵赖审计日志**：
   - 每次草稿创建、确认、驳回、执行结果均追加写入 `security/action_audit.jsonl`（字段：`timestamp, draft_id, session_id, user_id, role, action_name, target_slice, evidence_summary, sql_trace_ids, status, external_ticket_id, operator_note`）。

---

### 3.4 LangGraph 与 FastAPI 接口契约

#### `DataAgentState` 扩展（[agent/state.py](../agent/state.py)）
```python
class DataAgentState(TypedDict, total=False):
    # ... 保留原有字段 ...
    ontology_brief: str               # 命中诊断词时注入的精简本体路径与护栏
    pending_action_draft_id: str | None
```

#### `/api/ask` 响应增量（向后兼容）
原有字段（`answer`, `sql`, `chart`, `trace_id` 等）完全不变，仅在命中 Action 前置条件时新增可选字段：
```json
{
  "thread_id": "t_xxx",
  "answer": "……（四段式诊断结论）",
  "action_draft": {
    "draft_id": "act_20261222_001",
    "action_name": "open_refund_investigation",
    "label": "发起渠道退款异常排查工单",
    "status": "PENDING_APPROVAL",
    "execution_mode": "human_approval_required",
    "target_slice": {
      "order_month": "2026-10",
      "region": "华东",
      "category": "家电",
      "channel": "wx_mini"
    },
    "evidence": {
      "net_pay_delta": -83547.85,
      "refund_rate_base": 0.038,
      "refund_rate_current": 0.250,
      "refund_rate_delta": 0.212
    }
  }
}
```

#### 新增 Action HTTP API（[app/server.py](../app/server.py)）
- `GET /api/actions/{draft_id}`：查询草稿详情、状态与外部工单回执。
- `POST /api/actions/{draft_id}/confirm`：
  - 请求体：`{"user_id": "...", "role": "...", "note": "可选补充说明"}`
  - 行为：校验角色权限 + 状态为 `PENDING_APPROVAL` + 幂等锁 → 调用 `ActionAdapter.execute()` → 返回 `EXECUTED` 及 `external_ticket_id`。
- `POST /api/actions/{draft_id}/reject`：
  - 请求体：`{"user_id": "...", "role": "...", "reason": "驳回原因"}`
  - 行为：状态置为 `REJECTED` 并记入审计日志。

---

## 4. 开关控制、测试与上线计划

### 4.1 功能开关与灰度回滚
- 在 `.env` 增加 `ENABLE_ONTOLOGY_ACTIONS=true`（默认可随时切 `false` 退回纯只读问数模式，零影响现有链路）。

### 4.2 测试与评测扩展
1. **单元测试（`tests/`）**：
   - `test_ontology.py`（已通过 4/4）：本体加载、指标对齐、BFS 路径、约束校验。
   - `test_diagnosis.py`（新增）：验证华东家电 2026-10 三步下钻结果、明细无权限时的降级提示。
   - `test_actions.py`（新增）：前置条件未达标不生成草稿、达标生成草稿、重复确认幂等、越权角色确认返回 `403`、Prompt 文本无法伪造证据数值。
2. **离线评测集扩展（`eval/dataset.jsonl`）**：
   - 新增 20 题（10 题跨对象诊断路径 + 5 题 Action 精准触发/不误触 + 5 题越权 Action 红队拦截），纳入 `scripts/ci.sh` 与 GitHub Actions。

### 4.3 实施排期（建议 3 个小迭代）
1. **Step 1（本体校验 + 复合诊断工具）**：实现 `semantic/validator.py`、`agent/diagnosis.py` 与 `tests/test_diagnosis.py`。
2. **Step 2（Action 引擎 + 持久化 + API）**：实现 `actions/*`、`app/server.py` 路由与 `tests/test_actions.py`。
3. **Step 3（前端卡片 + 评测回归）**：在 `app/static/` 增加 Action 预览确认卡片，补充 20 道离线评测题并跑通 `bash scripts/ci.sh`。
