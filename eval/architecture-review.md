# 架构复盘：编排留在 LangGraph

这个助手先锁定口径，再查数，再按角色改写 SQL，最后用上一次成功的查询结果计算贡献度。口径确认要停在同一次进程里，等用户选择后再继续。

## 决定

编排继续用 LangGraph。语义层、SQL 网关和贡献度留在确定性 Python 里。模型只选择下一步工具，不提供角色，也不直接给出贡献度金额。

角色放在图的 state 里。`execute_sql` 只从 state 读取角色。没有角色时按华东运营处理。

## 和 ADK 的对照

Google ADK 可以用代码声明 agent、tool 和 workflow。这次没有把项目改写成 ADK，也没有运行 ADK。下面是设计对照。

口径反问已经用 LangGraph 的 interrupt 和进程内 MemorySaver 实现。恢复必须留在同一个进程。换成 ADK 要重做这一层暂停。

信任边界在 `security/sql_gateway.py`。换编排框架不会放宽行级过滤、列脱敏和语句拒绝。

四个评测版本是关掉语义层、网关或贡献度之后的合同消融。ADK 不提供这组开关。

真实模型回归为每轮记录根 Trace、模型生成、SQL 执行和贡献度回退，明细保存在本地 JSONL。配置 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY` 和 `LANGFUSE_HOST` 后，回归 Trace 通过 OTLP 上传，上传耗时不计入答复耗时。赞踩仍使用现有评分接口。密钥不放进镜像。

## 部署

本机页面默认监听 `127.0.0.1:8765`。容器里的进程监听 `0.0.0.0`，compose 只把端口发布到 `127.0.0.1:8765`。`execute_sql` 不暴露到公网。
