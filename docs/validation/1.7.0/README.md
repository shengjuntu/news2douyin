# v1.7.0 调度回放验证记录

2026 年 12 月 16 日。使用 Python 3.12、临时 SQLite 数据库与隔离的 PostgreSQL 16.2。未访问用户线上实例。演示数据均为虚构，真实执行结果尚未接入。

## 检查结果

| 范围 | 结果 |
|---|---|
| 相关回归测试 | 299 通过、1 跳过、4 条警告。覆盖 Wiki、PostgreSQL 集成、贸易政策、关税监测、焦点、国家目录、世界态势与雷达等。缺少 redislite，跳过 tests/test_focus_lifecycle.py 内的 FalkorDB 实例测试 |
| 回放专项 | 14 项全部通过，已含在回归组中。包含两种数据库上的快照写入、只读回放、预算边界、单日重现、六组指标、顺序校验、旧版降级、替换、撤下和异常回滚 |
| 时点隔离 | 在早期快照后添加国家和 Wiki 页面，原报告不变。七天报告的前三天与同起点的三天报告逐日相同。禁止读取实时 Wiki 及当前试排后仍能复现。将事件可见时间、有效期或核对时间移到保存之后，该日被排除 |
| 事务与异常 | 模拟快照写入失败，原计划和快照同时保留。破坏压缩内容、修改版本或加入未来依据后，异常日期不进入六组结果。旧计划仅保留下载，不合成当日候选 |
| 浏览器 | Chromium 分别在 1366 与 390 像素宽度下验证。演示能查看六组结果、逐日依据、翻页、筛选差异、改纵深对象和每日预算。七天 CSV 有一行表头、42 行数据。未观察到脚本错误或页面横向溢出 |
| 逐版升级 | 使用安装后的 wheel 从 v1.0 逐版升到 v1.7。v1.6 原计划可下载，页面显示缺少完整候选。替换后六组可回放。重启后同一组参数输出逐字节一致的 JSON。既有问题、深度核对、每日批次和分领域清单仍可读取 |
| MCP | 本地预览服务与 SDK 验证只读和提议访问，页面、问题、主张及分支可读，重复提议能识别。未增加执行权限 |

## 合成数据规模检查

在完整目录的 249 个研究对象上，为五个领域设置 L4 目标。连续七个模拟研究日，每天 5,478 个候选任务，每天 20 点。两次回放均逐日复现联合调度动态借用的原入选顺序，报告校验值相同。

| 运行 | 候选题次 | 分组 | 快照压缩内容总字节 | 回放 SELECT 语句数 | 耗时 |
|---|---:|---:|---:|---:|---:|
| 第一次 | 38,346 | 6 | 3,490,299 | 1 | 3.195 秒 |
| 第二次 | 38,346 | 6 | 3,490,299 | 1 | 3.247 秒 |

此处只计回放计算和读取，不含建库、HTTP 传输或页面渲染。一次查询按日期流式读取，日内计算使用同一份候选。压缩字节数不包含表、索引、原有联合计划及数据库日志。该规模样本没有事件，不能据此推断实际资料库的响应时间或磁盘占用。含事件和重复报道的七天演示结果见[使用指南](../../WIKI-REPLAY-1.7.md)。

## 复测

在安装项目和测试依赖的源码根目录执行。数据库测试工具需要隔离 PostgreSQL 和 pgserver，并行回归需要 pytest-xdist。请使用测试数据库。

```bash
python tools/check_wiki_replay.py --days 7
python tools/run_postgres_test_server.py -- python -m pytest -q -rs tests/test_wiki_replay.py --disable-warnings --tb=short
python tools/run_postgres_test_server.py -- python -m pytest -n 4 --dist loadfile -q -rs tests/test_wiki*.py tests/test_postgres_integration.py tests/test_trade_policy.py tests/test_tariff_watch.py tests/test_workspace92.py tests/test_country_directory.py tests/test_focus_mcp.py tests/test_world_reading_navigation.py tests/test_country_observation.py tests/test_daily_radar_ui.py tests/test_focus_leads.py tests/test_world_story_index.py tests/test_focus_lifecycle.py --disable-warnings --tb=short
```

本版验证了历史输入隔离、策略差异与重现性。入选、估算复核题次、覆盖对象与领域组合均为计划层指标。没有假设任何研究已经完成，也没有在线派发。
