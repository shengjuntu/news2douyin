# Wiki 目录 Agent 验证记录 · 0.95.0

2026 年 12 月 16 日。在隔离目录、临时数据库和本机回环服务上测试。数据均为教学模拟，不涉及正式账户或生产环境。

| 检查 | 结果与范围 |
|---|---|
| 既有项目回归 | 原有测试集运行 2,083 项通过，610 项跳过，21 条警告。此轮在新增 Agent 用例前启动 |
| 最终 Wiki 与工作区专项 | 53 项通过，4 条警告。其中 22 项为本次新增，覆盖独占领取、增量、并发修改、字幕、插件、模型适配、路径、审核及无变化回执。与前一轮有重叠 |
| PostgreSQL | 在独立 PostgreSQL 16.2 实例另跑原有集成测试，14 项通过，1 条警告 |
| 原位升级模拟 | 0.94 创建 SQLite 历史页，在独立安装的 0.95 wheel 上修改、重启，三版历史、正文和来源可读 |
| 独立进程 | 安装后的 watch 在任务提交前保持空闲。HTTP 点击提交后首轮写入 2 页。只改一份表格，再次提交 1 页待审，正式页仍保留人工确认前的原值 |
| 外部 Agent 提交 | 实际运行 prepare 后读取四条模拟证据，整理为下方草稿，调用 deliver，验证服务仅创建 1 条待裁决记录 |
| 模型适配 | 使用本地模拟 Chat Completions 接口，核对授权头、上下文筛选和返回提案进入人工审核。没有评测真实模型的事实质量 |
| MCP 兼容 | Python MCP 客户端连接本机 HTTP 服务，验证两种角色、检索与提案、相同编号重试和待审页不可检索 |
| 浏览器 | Chromium 下完成收件箱、逐页裁决、人工合并、最终报告和历史版本跳转。1366 和 390 像素宽度均无页面横向溢出 |

## 两组独立示例

1. [裁决前](pending95-1366.png)与[裁决后](report95-1366.png)展示本地规则模式处理同一统计口径出现不同数字的情况。另有[窄屏待审](pending95-390.png)和[窄屏报告](report95-390.png)。运行 `python tools/wiki_inbox_preview.py --agent-demo` 可以复现。
2. 外部 Agent 模式的[输入](example-context.json)、[交付计划](example-plan.json)、[页面草稿](example-page.md)和[提交后报告](example-summary.md)展示卸船、签收、销售三个不同环节。此例保留待审状态。上下文和任务号只用于阅读示例。

未连接真实 RunDesk、远程模型、语音或视频插件，也没有测试跨主机共享挂载。默认模式不做音视频解码。外部插件仅验证接收、引用和复核流程。完整限制见[运行指南](../../WIKI-AGENT-0.95.md)。

## 复测

```bash
python -m pip install -e ".[dev,research,assets]"
python -m pytest -q tests/test_wiki_agent.py tests/test_wiki_inbox.py tests/test_wiki93.py tests/test_wiki_mcp.py tests/test_workspace92.py
```
