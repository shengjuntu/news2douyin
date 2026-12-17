# v1.8.0 研究任务派发验证记录

2026 年 12 月 17 日。使用隔离目录、临时 SQLite 数据库、PostgreSQL 16.2、Python 3.12、MCP Python SDK 2.3.0。未连接用户正在使用的服务、数据库、模型或付费账户。

## 两条验证路径

1. 用 Go 1.25.12 编译 RunDesk v0.77.0 源码。在回环地址启动独立的 RunDesk `-demo` 进程和 News2Douyin MCP 服务。使用 SDK 完成握手、读取五个工具、领取、核对和请求取消。队列暂停时领取第一题，重复领取没有创建第二份远端任务。并发上限为 1，尝试领取另一题被拒绝。取消第一题后领取第二题，恢复演示队列，第二题完成。最终远端一共两项任务。
2. 用可注入故障的模拟队列验证中断、提交前断线、远端已接收但响应丢失、重试、接收回执与任务归属不一致、取消和完成竞争、凭据变化。断线恢复使用原请求编号，明确重试才生成新的尝试号。这些故障由测试替身构造，未在正式运行的 RunDesk 上制造故障。

## 覆盖范围

| 检查 | 结果 |
|---|---|
| 相关回归组 | 360 项通过，无跳过。包括 Wiki、PostgreSQL、关税与贸易政策、研究助手、焦点、国家目录、世界态势、雷达及 FalkorDB 实例测试 |
| 任务派发专项 | 18 项通过，已含在回归组。并发测试在两种数据库上临时移除进程内互斥，五次并发领取同一题仅产生一次远端提交。超额、超并发、无效版本、跨日、权限混用均被拒绝 |
| 页面 | Chromium 在 1366 与 390 像素宽度下验证。临时库中从勾选、批准、领取、核对、模拟失败、重试到完成，再验证远端取消与领取前撤销。无页面脚本报错或横向溢出 |
| 旧版升级 | 使用安装后的 v1.7.0 wheel 生成 Wiki 资料、联合计划及完整回放，再从 v1.8.0 wheel 启动同一数据库。默认关闭派发，旧报告逐字节一致 |
| 进程重启 | 模拟远端接收后回执丢失，启动新的 Python 进程读取同一数据库并核对，找回原任务，未二次提交，原题只占 2 点，原回放保持一致 |

## 复测

请使用隔离数据库。在已安装项目和测试依赖的源码根目录执行下列命令。回归使用 pytest-xdist、pgserver、Beautiful Soup、pypdf 及项目持续集成配置中的 FalkorDB 依赖。

```bash
python tools/check_wiki_dispatch.py --rundesk /path/to/rundesk
python tools/run_postgres_test_server.py -- python -m pytest -q -rs tests/test_wiki_dispatch.py --disable-warnings --tb=short
python tools/run_postgres_test_server.py -- python -m pytest -n 4 --dist loadfile -q -rs tests/test_wiki*.py tests/test_postgres_integration.py tests/test_trade_policy.py tests/test_tariff_watch.py tests/test_workspace92.py tests/test_country_directory.py tests/test_focus_mcp.py tests/test_world_reading_navigation.py tests/test_country_observation.py tests/test_daily_radar_ui.py tests/test_focus_leads.py tests/test_world_story_index.py tests/test_focus_lifecycle.py tests/test_research_v1.py tests/test_research.py tests/test_causal_rundesk_dispatch.py --disable-warnings --tb=short
```

[使用指南](../../WIKI-DISPATCH-1.8.md)中记录配置方法。演示模式验证了真实队列协议和状态转换。真实部署中的网络、工作区授权、模型可用性、研究质量及实际费用均未验证。
