# Data Agent · 企业问数

[![离线回归](https://github.com/anniexxx9999/data-agent/actions/workflows/regression.yml/badge.svg)](https://github.com/anniexxx9999/data-agent/actions/workflows/regression.yml)

**“微信小程序 10 月销售额是多少？”** 在这套模拟电商数仓中，按下单金额算是 **133.53 万元**，按实付净额算是 **108.09 万元**。两条 SQL 都能执行。这个项目让用户先选口径，再沿用同一口径追问，并能回看每轮的查询依据。

[交互演示文件](docs/demo.html) · [现场演示脚本](docs/demo.md) · [面试讲解](docs/interview.md) · [部署与回归手册](RUNBOOK.md)

## 看一次下滑拆解

![华东家电实付净额变化，微信小程序和 Android 下降，网页和 iOS 上升](docs/demo.png)

微信小程序减少了 8.35 万元，为什么总额只少了 2.18 万元？Android 也在下降，网页和 iOS 的增长抵消了部分降幅。这个分解能定位需要排查的渠道。要判断退款是否造成下滑，还需要交易和退款明细。[查看实际 SQL 与回答](eval/reports/live.md#net-1)

## 系统架构

```mermaid
flowchart TD
    UI["问数页面 · FastAPI"] --> R["resolve · 识别指标与上下文"]
    M["指标定义 YAML"] --> R
    R -->|有歧义| C["clarify · 等待用户选择"]
    C -->|恢复会话| A["agent · DeepSeek"]
    R -->|口径明确| A
    K["历史 SQL 检索"] --> A
    A -->|工具调用| T["tools · 绑定当前角色"]
    T -->|查询| G["SQLGlot 网关 · 只读 / 行过滤 / 脱敏"]
    G --> D[("DuckDB 模拟数仓")]
    D -->|查询结果| A
    T -->|复用查询结果| F["贡献度计算"]
    F --> A
    A --> O["回答 · SQL · 图表"]
    A -.-> L["本地 Trace / Langfuse"]
    G -.-> L
    classDef accent fill:#07584d,color:#fff,stroke:#07584d
    class R,G,F accent
```

- [会话编排](agent/graph.py) 用 LangGraph 保存会话状态。用户确认口径后，后续问题可以改变月份和区域。当前使用进程内检查点，重启后会话会丢失。
- [权限网关](security/sql_gateway.py) 在执行前解析 SQL，按[角色策略](security/policies.yaml)改写查询。页面允许切换演示角色，生产部署还需要服务端身份认证。
- [贡献度工具](agent/attribution.py) 根据查询结果计算各组净变化。匹配到所需拆解后可直接返回报告，减少模型重复调用。

## 如何验证

| 验证层 | 已记录结果 | 检查范围 |
|---|---:|---|
| [GitHub Actions](https://github.com/anniexxx9999/data-agent/actions/runs/49195381765) | 71/71 | pytest，含下面的离线评测 |
| [离线评测](eval/reports/v0.4.md) | 100/100 | SQL、口径、归因、权限和边界规则 |
| [真实模型](eval/reports/live.md) | 5/5 | 三轮追问、SQL 重放、金额和渠道结论 |
| [Docker HTTP](docs/evidence/http-docker-smoke.json) | 6/6 | 澄清与恢复分开计，逐条读回 Trace |
| [权限回归](docs/evidence/permissions-latest.json) | 8/8 | 越权、脱敏、只读、空结果等固定场景 |

同一条渠道归因问题的两次采样中，模型调用从 10 次降到 2 次，Token 从 49,913 降到 4,925，总耗时从 18.55 秒降到 2.48 秒。首轮 GMV 查询则从 4.12 秒变为 4.55 秒。[完整对照](eval/reports/live.md#归因提速对照)仅代表这组样本，不能推算线上平均延迟或通用准确率。

## 运行项目

**无需密钥**　下载 [demo.html](docs/demo.html) 后用浏览器打开。演示使用固定数据，可切换口径、查看追问过程和复算 SQL。安装 uv 后可在项目根目录运行 `bash scripts/ci.sh`。

**真实问数**　准备 Docker，在仓库根目录执行以下命令。模型调用会消耗额度。

```bash
cp -n .env.example .env
# 在本地 .env 填入 DEEPSEEK_API_KEY
docker compose up --build --wait
```

打开 [本地问数页面](http://127.0.0.1:8765)。端口已占用时参见 [Docker 一键启动](RUNBOOK.md#docker-一键启动)。Langfuse 可选。
