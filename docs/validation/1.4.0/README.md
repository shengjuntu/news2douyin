# v1.4.0 每日增量验证记录

2026 年 12 月 16 日。使用 Python 3.12、临时 SQLite 和隔离 PostgreSQL 16.2 实例。未连接用户生产数据库，未向外部模型或 RunDesk 发送任务。下列测试范围有重叠，计数不能相加。

| 检查 | 结果与范围 |
|---|---|
| 每日增量专项 | 17 通过。覆盖六路材料、按题合并、关键词限于同一材料、历史批次、撤回、过期来源、并发、失败恢复、审批、时区与定时开关 |
| Wiki 与邻接模块 | 不启用 PostgreSQL 的测试组 205 通过，16 跳过，4 条警告。覆盖 Wiki、焦点、国家目录、世界态势与雷达等选定模块 |
| PostgreSQL 集成组 | 35 通过，1 条警告。含旧数据、增量整理及重跑验证 |
| PostgreSQL 扩展组 | 71 通过，1 跳过，1 条警告。环境缺少 redislite，未执行 tests/test_focus_lifecycle.py 的 FalkorDB 实例用例 |
| 逐版安装与重启 | 在测试数据上从 1.0、1.1、1.2、1.3 升至 1.4。安装 wheel 后运行主应用，检查旧清单、问题、规划、日常记录与审核决定，重启后再次提交被拒绝 |
| 浏览器 | 1366 与 390 像素宽度，检查筛选、按题审核、重跑及回查，未观察到脚本错误或页面横向溢出 |
| MCP SDK | 临时服务及两种权限。只读列出 14 个工具，允许提议时共 17 个，复测引文、主张与分支提议。未开放每日审核写入工具 |

## 可重复的规模实验

```bash
python tools/check_wiki_daily.py --rows 500000
```

用本地生成的焦点线索，每五条共享同一基础网址，变化跟踪参数。为目录内国家的五个领域设置 L4 规划，预先登记一道问题。计时从申请整理开始，到读取本次结果结束，不含生成输入和初始建库。

| 运行 | 输入 | 合并后 | 已有问题 | 新题线索 | 按题合并 | 仅归档 | 批次 | 耗时 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 首次 | 500,000 | 100,000 | 33,334 | 33,333 | 1 | 33,333 | 1 | 189.512 秒 |
| 重跑 | 500,000 | 100,000 | 33,334 | 33,333 | 1 | 33,333 | 1 | 148.045 秒 |

两次运行结束后，库中只有一批、10 万组结果和原来的一道问题。该实验检查分组、重复运行与人工审核的边界。输入分布固定，不能推断真实新闻去重率、语义准确率、生产 PostgreSQL 延迟或全量 GDELT 的处理能力。相同输入重跑仍需读取与计算。

## 其他复测命令

在已安装项目依赖及相应测试依赖的源码根目录执行。数据库测试需要可启动隔离 PostgreSQL 的环境。完整浏览器演练见随包的 [每日增量使用指南](../../WIKI-DAILY-1.4.md)。

```bash
python -m pytest -q tests/test_wiki_daily.py
python -m pytest -n 4 --dist loadfile -q tests/test_wiki*.py tests/test_workspace92.py tests/test_country_directory.py tests/test_focus_mcp.py tests/test_world_reading_navigation.py tests/test_country_observation.py tests/test_daily_radar_ui.py tests/test_focus_leads.py tests/test_world_story_index.py tests/test_focus_lifecycle.py --disable-warnings --tb=short
python tools/run_postgres_test_server.py -- python -m pytest -q -rs tests/test_country_observation.py tests/test_world_reading_navigation.py tests/test_focus_mcp.py tests/test_postgres_integration.py tests/test_world_story_index.py --disable-warnings --tb=short
python tools/run_postgres_test_server.py -- python -m pytest -q -rs tests/test_focus_lifecycle.py tests/test_daily_radar_ui.py tests/test_focus_leads.py tests/test_world_story_index.py tests/test_country_observation.py tests/test_world_reading_navigation.py tests/test_focus_mcp.py tests/test_wiki_daily.py --tb=short --disable-warnings
```
