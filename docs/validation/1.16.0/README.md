# News2Douyin 1.16.0 界面与 KnowledgeProbe 验收

2026 年 12 月 18 日。基线为 News2Douyin 1.9.0 和 KnowledgeProbe 0.10.0。测试使用临时目录和隔离数据库。未连接正式库、真实网站或付费模型进行研究，未部署到线上。

## 分版记录

| 版本 | 重点 | 当版回归 | 独立安装后打开的页面数 |
| --- | --- | --- | --- |
| 1.10.0 | 四个主入口、四个雷达频道、归档与工具 | 27 通过 | 7 |
| 1.11.0 | 知识库四个入口、查找与返回 | 27 通过 | 7 |
| 1.12.0 | 国别领域、问题与核对记录 | 10 通过 | 8 |
| 1.13.0 | 知识发现与待我处理 | 48 通过，1 跳过 | 10 |
| 1.14.0 | 计划内补查、同步、送审与撤回 | Wiki 组 258 通过，6 跳过。修正同源策略后直连接口 5 项通过 | 10 |
| 1.15.0 | 长期专题、独立研究项目与贸易观察 | 28 通过，5 跳过 | 11 |
| 1.16.0 | 从采纳到稿件、作品和交接 | 两轮选定回归合计 401 项不同测试通过 | 15 |

每个版本各有一个 wheel。解压后默认只安装 release-1.16.0 里的包。release-history 里是便于分阶段比对的中间版，建议使用独立环境和测试数据。每个 wheel 经 ZIP 校验，安装到各自独立的路径，确认版本、导航和对应页面可访问。

## 回归范围

使用 Python 3.12，首轮 378 项通过，21 项缺少可选依赖或 PostgreSQL 测试地址。第二轮使用临时 PostgreSQL 16.2、FalkorDB 4.22.1 及附加解析依赖，包含首轮跳过的文件、关联测试和两项新增的 SQLite / PostgreSQL 稿件验收，170 项全部通过。两轮存在重叠，按测试标识去重后为 401 项。最后对知识入口、补查与创作专项复测 16 项通过。测试日志含第三方弃用警告。以上是本轮选定范围，未覆盖整个项目的所有测试。

### 复测

在安装项目、开发依赖和可选测试依赖的隔离环境中运行。PostgreSQL 测试服务使用临时目录并在结束时退出，需安装 pgserver 0.1.4。图测试需要与 CI 一致的 FalkorDB Lite 0.11.0 和 FalkorDB 1.4.0，网页与文档解析需要 beautifulsoup4、lxml 和 pypdf。

```sh
python tools/check_knowledge_probe.py ../knowledge-probe-v0.10.0
python ../knowledge-probe-v0.10.0/checks/check_news2douyin.py .
python tools/run_postgres_test_server.py -- python -m pytest -q -rs tests/test_wiki*.py tests/test_{navigation_daily,workspace92,attention_ui,world_reading_navigation,gdelt_events_ui,focus_ui,content_foundation,daily_radar_ui,research_archive,export_discovery_workbench,trade_needs_workbench,trade_review_workbench,workbench_materials_ui,workbench_trash,weekly_saturday_issue,export_weekly,export_weekly_shared_studies,video_workbench,script_workbench,short_scripts}.py
```

上面是 Bash 命令。新建集群只在本机短时监听。在多人共用的服务器上请使用隔离环境。

### 越南演练

- 使用 KnowledgeProbe 本身的 HTTP 处理器和离线样本。未批准前没有新研究。相同请求提交两次只启动一个任务，查阅 3 个样本站点。选取一条正文引用，模拟人工复核并送至原问题。重复送审只保留一个结果。
- 经人工采纳后打开可编辑初稿。重复提交仍是同一稿件，分析不允许直接标为事实。撤回后证据的有效状态重算，已有稿件保留原快照。多份依据支持相同主张时合并口播，保留全部引用。无效、过期、跨站或未采纳请求不能出稿。
- 验证超时核对、尝试号、跨题拦截、失败重试与取消后迟到的结果。反向兼容测试也核对了原有 MCP 成果回传及收件箱导入路径。
- 用 Chromium 依次检查 1280、375、320 像素宽度下的 19 个页面，包括事件雷达、知识库四页、补查进度、研究项目、外贸周报、创作中心和脚本编辑器。检查导航、日刊返回、搜索结果回退、补查提交、采纳和打开稿件。未发现横向溢出或未捕获的脚本异常。

### 生产使用前

正式派发默认关闭。先参阅 [接入说明](../../KNOWLEDGE-PROBE.md)。正式环境需要匹配的国家站点子图和可用的真实证据，屏蔽演练材料。单次限 1 至 8 个站点。正文引用需要人核对。关闭页面不会自动同步完成状态，返回后请点“同步进度”。首页的近期线索汇总只读近七天中最近 2,000 组已匹配材料，历史记录可从每日增量回查。点数控制调度，实际费用需按账单核实。
