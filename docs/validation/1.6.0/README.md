# v1.6.0 联合预算验证记录

2026 年 12 月 16 日。使用 Python 3.12、临时 SQLite 数据库与隔离的 PostgreSQL 16.2。未访问用户线上实例。国别任务、新闻及此前计划使用演示数据。试排与保存通过项目实际代码执行。

## 验证范围

| 检查 | 结果 |
|---|---|
| 相关回归组 | 285 通过、1 跳过、4 条警告。覆盖 Wiki、PostgreSQL 集成、贸易政策、关税监测、焦点、国家目录、世界态势与雷达等。缺少 redislite，跳过 tests/test_focus_lifecycle.py 内的 FalkorDB 实例测试 |
| 联合预算专项 | 13 项全部通过，已含在回归组中。包含两种数据库上并发提交同一计划、过期提交、同日替换、跨日补偿、撤下、空计划、归并、越界、状态限制、不同领域共用预算、筛选与翻页 |
| 分配规则 | 在专项测试中另用固定种子生成 500 组输入，枚举可达成本，核对主动保障、事件上限、余量、借用金额和倒序输入稳定性。6 点保障下，面对 5、3、3 点三道题，能找到 3 加 3 的组合 |
| 页面 | Chromium 在 1366 和 390 像素宽度下查看试排和明细。检查了双重触发、依据跳转、非法比例拦截、重新试排、保存、筛选、替换和撤下。未观察到脚本错误或页面横向溢出 |
| 安装升级 | 使用安装后的 wheel，从 v1.0 逐版本升级到 v1.6。旧清单继续匹配，旧问题、已确认深度、每日批次保留。保存联合计划后重启，能读回同一份快照并按日导出 |
| MCP | 通过本地服务和 SDK 复测只读及提议两类访问。页面、问题、主张及分支均可读，重复提议能识别。未新增派发或预算写入工具 |

## 合成数据规模检查

在完整目录的每个对象上给五个领域设置 L4 目标，无已有研究或事件。下表为同一轮测试的本机结果，耗时只包括试排，不含服务启动、保存、HTTP 序列化和浏览器渲染。

| 对象 | 领域 | 候选 | 预算点数 | 入选题数 | 剩余点数 | SELECT 次数 | 耗时 |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 249 | 5 | 5,478 | 20 | 10 | 0 | 35 | 0.710 秒 |
| 249 | 5 | 5,478 | 10,000 | 3,682 | 3 | 35 | 1.253 秒 |

第二轮有 3 点未用，所有尚未入选的整题都超过 3 点。已校验成本之和、未分配余额及对象覆盖。重复保存后一共 1 份联合计划，新增登记问题 0 道。上述读次数是该临时库的 SELECT 语句数，不能据此推断生产系统在高并发、复杂事件或大量关联证据下的响应时间。

## 复测

在已安装项目与测试依赖的源码根目录执行。数据库测试工具需要隔离 PostgreSQL 和 pgserver，并行回归需要 pytest-xdist。请使用测试数据库。

```bash
python tools/check_wiki_budget.py
python tools/run_postgres_test_server.py -- python -m pytest -q -rs tests/test_wiki_budget.py --disable-warnings --tb=short
python tools/run_postgres_test_server.py -- python -m pytest -n 4 --dist loadfile -q -rs tests/test_wiki*.py tests/test_postgres_integration.py tests/test_trade_policy.py tests/test_tariff_watch.py tests/test_workspace92.py tests/test_country_directory.py tests/test_focus_mcp.py tests/test_world_reading_navigation.py tests/test_country_observation.py tests/test_daily_radar_ui.py tests/test_focus_leads.py tests/test_world_story_index.py tests/test_focus_lifecycle.py --disable-warnings --tb=short
```

三个可以直接试用的预算场景和预期结果见[联合预算使用指南](../../WIKI-BUDGET-1.6.md)。这些检查验证了规则和数据保存行为。调度对真实课题覆盖率及等待时间的影响仍需历史回放检验。
