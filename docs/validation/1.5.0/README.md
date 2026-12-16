# v1.5.0 事件复核验证记录

2026 年 12 月 16 日。使用 Python 3.12、临时 SQLite 数据库与隔离的 PostgreSQL 16.2。未访问用户线上实例。TradeView 响应为本地构造数据。关税工作进程、数据库、网页及保存流程均运行项目代码。

## 已验证范围

| 检查 | 结果 |
|---|---|
| 本次选择的回归组 | 272 通过、1 跳过、4 条警告。覆盖 Wiki、PostgreSQL 集成、贸易政策、关税监测、焦点、国家目录、世界态势与雷达等。缺少 redislite，跳过 tests/test_focus_lifecycle.py 内的 FalkorDB 实例测试 |
| 事件专项 | 22 通过，已含在回归组中。包括两种数据库上的关税工作进程、公告发布方、贸易伙伴、WITS 年度变化口径、历史基线、重复转载、有效期、已核实题、旧批次补索引、失败回滚、保存冲突及来源回查 |
| 演示和界面 | 1366 与 390 像素宽度下验证预算、原计划切换、顺序变化、证据展开、保存与部门筛选。未观察到脚本错误或页面横向溢出 |
| 逐版升级 | 使用安装后的 wheel，从 v1.0 逐版升级到 v1.5。保持旧问题、已确认深度、规划、批次与既有清单。在 v1.4 数据上重新整理，识别乙国部长任命对应的负责人问题。重启后仍可回查事件理由、旧批次和新清单 |
| MCP | 临时服务和本地 SDK 复测，只读列出 14 个工具，允许提议时共 17 个。未给 Agent 增加保存研究清单的权限 |

## 重复报道实验

使用 `python tools/check_wiki_events.py --rows 50000` 构造 5 万条焦点线索，每五条共享一个网址。所有标题都涉及同一项虚构的甲国对乙国加征关税事件，刻意测试多个来源同时命中同一问题的情况。两个国家均已登记三个基础问题。

| 运行 | 合并后 | 影响题数 | 整理 | 试排 | 试排 SELECT 语句数 | 批次 |
|---|---:|---:|---:|---:|---:|---:|
| 首次 | 10,000 | 1 | 16.318 秒 | 0.423 秒 | 11 | 1 |
| 重跑 | 10,000 | 1 | 12.975 秒 | 0.500 秒 | 11 | 1 |

两次运行均只提醒甲国的关税文件问题。两种试排各用 2 点，均只入选 1 项。试排没有读取原始焦点线索表或反复解码每日资料全文。把核对日期推至提醒到期后，候选、顺序、预算和结果指纹恢复。该实验使用临时 SQLite 库，不含网络、采集及生成输入的耗时。不能推算真实新闻准确率或生产库吞吐量。

## 复测命令

在已安装项目与测试依赖的源码根目录执行。数据库测试工具需要可用的隔离 PostgreSQL 环境和 pgserver。并行回归需要 pytest-xdist。请勿使用生产数据库做验证。

```bash
python tools/check_wiki_events.py --rows 50000
python tools/run_postgres_test_server.py -- python -m pytest -q -rs tests/test_wiki_events.py --disable-warnings --tb=short
python tools/run_postgres_test_server.py -- python -m pytest -n 4 --dist loadfile -q -rs tests/test_wiki*.py tests/test_postgres_integration.py tests/test_trade_policy.py tests/test_tariff_watch.py tests/test_workspace92.py tests/test_country_directory.py tests/test_focus_mcp.py tests/test_world_reading_navigation.py tests/test_country_observation.py tests/test_daily_radar_ui.py tests/test_focus_leads.py tests/test_world_story_index.py tests/test_focus_lifecycle.py --disable-warnings --tb=short
```

演示和升级步骤见 [事件复核使用指南](../../WIKI-EVENTS-1.5.md)。
