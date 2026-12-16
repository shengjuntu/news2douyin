# News2Douyin 1.3.0 验证记录

2026 年 12 月 16 日，Linux 与 Python 3.12，临时数据库和虚构资料。各组测试有交集，不能简单相加。

| 范围 | 结果 |
|---|---|
| Wiki、工作区、国家目录、国别观察、焦点 MCP 及阅读导航 | 159 项通过、3 项因未启用 PostgreSQL 跳过、4 条警告。包含 15 个新增试排用例 |
| 临时 PostgreSQL 16.2 | 国别观察、阅读导航、焦点 MCP 和数据库集成共 27 项通过，1 条警告，包含上一组跳过的 3 项。另实跑旧资料撤回后的重新试排、保存、重放、替换、清空。两进程竞争首次保存不同方案，只有一份写入，另一份收到版本冲突 |
| 同等预算 | 甲乙丙三国共同 L1，甲国加深至 L3。9 点纵深入选甲国 3 项，9 点横向覆盖 3 国共 4 项。降到 2 点时均保留甲国 L1。切换明细不会重新分摊 |
| 目录规模 | 249 个对象、5 个领域、22 个内置问题，逐领域试排共 5,478 个候选。重复保存后共 5 份清单，正式题目数为 0。空库下每个领域首次试排 7 次 SELECT。未模拟生产资料量或大量主张 |
| 已安装 wheel 升级 | 不同进程在同一临时库依次运行 v1.0、v1.1、v1.2 和 v1.3。v1.3 可读 3 道旧问题、原核对结论与规划。重复保存后重启，清单仍为第 1 版，结果一致 |
| Chromium | 在宽 1,366 与 390 像素的视口检查试排页。实测切换国家组、保存、替换、改预算、筛选、预选单题、登记、查看分歧原文和清空。检查页面没有整页水平溢出或脚本报错 |
| Wiki MCP | 使用客户端 SDK 初始化只读与提案角色，核对 14 和 17 个工具，调用上下文、版本、问题、主张及分支查询，重试主张和分支提议。未开放清单写入工具 |

新增专项还验证了上海日期到期边界、冲突和复核合并计费、失效引文、补充题分歧、同名手工题去重、等待新版本、暂停、完成、组成员限制、未规划领域、过时表单、跨源请求、分页和特殊字符转义。

覆盖本次相关模块，未执行全部项目测试。没有接入生产数据、真实移动设备、外部模型或 RunDesk。预算点数只能用于比较工作量。

## 复测

在准备好测试依赖的源码根目录执行。数据库复测还需要临时 PostgreSQL 工具和驱动。

```bash
python -m pytest -q tests/test_wiki*.py tests/test_workspace92.py tests/test_country_directory.py tests/test_focus_mcp.py tests/test_world_reading_navigation.py tests/test_country_observation.py
python tools/run_postgres_test_server.py -- python -m pytest -q tests/test_country_observation.py tests/test_world_reading_navigation.py tests/test_focus_mcp.py tests/test_postgres_integration.py
python tools/check_research_tasks.py
python tools/wiki_inbox_preview.py --research-tasks-demo
```

[使用指南](../../WIKI-RESEARCH-TASKS-1.3.md) · [分版任务表](../../News2Douyin-版本任务表.md)

在 ZIP 解压后的工程根目录运行 `sha256sum -c SHA256SUMS.txt` 可检查完整性。
