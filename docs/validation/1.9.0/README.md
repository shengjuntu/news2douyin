# v1.9.0 研究成果验证记录

2026 年 12 月 17 日。Python 3.12，临时 SQLite 和隔离 PostgreSQL 16.2。未连接用户服务器、真实模型或计费账户。

## 回归结果

相关回归共 388 项通过，无跳过。其中 28 项来自本次新增的研究成果测试。原 360 项覆盖 Wiki、PostgreSQL、关税、贸易政策、研究助手、国家目录、世界态势、雷达、焦点和 FalkorDB 等模块。以下为选定回归组，不代表项目所有测试。

| 验收 | 实际结果 |
|---|---|
| 账单与成果去重 | 在两种数据库上临时移除进程内派发互斥。四次并发提交同一报告只留一条记录，四次并发登记同一明细只记一笔。不同任务复用明细编号被拒绝 |
| 新增、重复与分歧 | 与旧主张及同一报告内的其他主张对照。冲突需明确确认，互相矛盾的值不可同时采用。旧表单被拒绝 |
| 引用与撤回 | 重复原文要求精确位置，原版本变更使依赖的确认深度失效。证据页有后续修改时阻止撤回。模拟写入失败后，数据库与新增文件均已回退 |
| 调度 | 确认达到目标后，仍可保留补查事项。跨至次日仍有补查理由。结束补查后按原有规则重新试排。缺引文、未裁决和撤回均不会增加深度 |
| 页面与权限 | Chromium 1366 和 390 像素宽度试用，包含过账、撤回、分歧、补证、关闭、读取结果及登记费用。无横向溢出或页面脚本报错。另测缺少审批密钥、控制端冒充审批者、跨来源写入、非临时库的 sandbox 写入均被拒绝 |
| 升级与重启 | 在独立 Python 进程中从已安装的 v1.7 建立 Wiki 和回放，v1.8 创建任务并恢复丢失的回执，v1.9 接收旧任务并引用早期原文。再次重启仍可撤回。原始页面、账单及先前回放保持一致 |

## RunDesk 联调

使用从 RunDesk v0.77.0 源码编译的 Go 可执行文件启动独立本机 `-demo` 实例。MCP Python SDK 2.3.0 连接任务派发与研究成果两个地址。验证 5 个派发工具和 4 个成果工具。两项任务分别取消和完成。读取实际演示会话内相应运行的最终回复，重复读取未生成新报告。提交模拟费用两次只登记一条，结果仍需人工裁决。

RunDesk 自带演示回复是文字备忘录。结构化报告、三种材料场景、金额和网络故障由测试数据构造。正式模型对返回格式的遵守程度、真实来源可靠性、生产服务权限和实际费用尚待试运行。

## 复测

请使用独立测试环境，并安装项目及持续集成测试所用的可选依赖，包括 pytest-xdist、pgserver、Beautiful Soup、pypdf、MCP 和 FalkorDB。

```bash
python tools/wiki_inbox_preview.py --feedback-demo
```

关闭预览后，可单独运行以下命令。

```bash
python tools/check_wiki_dispatch.py --rundesk /path/to/rundesk
python tools/check_wiki_replay.py --days 2
python tools/run_postgres_test_server.py -- python -m pytest -q -rs tests/test_wiki_feedback.py --disable-warnings --tb=short
python tools/run_postgres_test_server.py -- python -m pytest -n 4 --dist loadfile -q -rs tests/test_wiki*.py tests/test_postgres_integration.py tests/test_trade_policy.py tests/test_tariff_watch.py tests/test_workspace92.py tests/test_country_directory.py tests/test_focus_mcp.py tests/test_world_reading_navigation.py tests/test_country_observation.py tests/test_daily_radar_ui.py tests/test_focus_leads.py tests/test_world_story_index.py tests/test_focus_lifecycle.py tests/test_research_v1.py tests/test_research.py tests/test_causal_rundesk_dispatch.py --disable-warnings --tb=short
```

[使用与升级指南](../../WIKI-FEEDBACK-1.9.md) · [分版任务表](../../News2Douyin-版本任务表.md)
