# News2Douyin 1.1.0 验证记录

2026 年 12 月 16 日。使用 Linux、Python 3.12、临时目录及虚构资料。各组测试有交集，结果分别列示。

| 范围 | 结果 |
|---|---|
| Wiki、工作区与国家目录 | 126 项通过，4 条警告。含 7 组新用例，覆盖跨国试填、同页重复计数、本地保留、发布、限定对象建题、过期提交、并发修订、重名保护和 v1.0 分支来源 |
| 项目其他回归 | 开发期间排除 Wiki 专项的回归有 2,050 项通过、610 项跳过、6 项初次失败。临时盘剩余 1.5 GiB，低于历史归档要求的 2 GiB。清理旧测试缓存后，原 6 项单独复测全部通过，未修改归档代码或测试。随后启用临时 PostgreSQL 的完整归档专项有 50 项通过。未重跑其余跳过项 |
| PostgreSQL 16.2 | 14 项集成测试通过，1 条警告。另在临时库测试旧模板、按版本建题、修订、回退、停用与恢复，以及原有主张和研究分支 |
| 安装包升级 | 在独立 Python 进程用 1.0.0 安装包创建 SQLite 原文、主张裁决、已过账问题、模板和乙国问题。换成 1.1.0 安装包，创建修订版和丙国问题。重启后回退，保留原有过账，乙国和丙国仍分别指向第 1 和第 2 版 |
| 浏览器 | Chromium 使用 1366、1280 与 390 像素宽的视口。检查提议列表、试填、修订、版本历史，实跑仅留本地、发布、乙国建题、修订、回退、停用、恢复与回查甲国原结论。检查的页面未出现脚本异常或整页水平溢出 |
| 批量复测 | 20 个对象，1,200 页，20 页同时命中全部对象，每个对象命中 79 页，去重后 1,200 页。试填和发布时仍为 1 题，明确选择后新增 19 题，再应用保留全部 20 题 |
| MCP 兼容 | 使用 MCP 客户端 SDK 与本地预览服务连接，只读角色 14 个工具，提案角色 17 个工具。验证主张读取、分支提议、重试、主张提议。未开放模板审批权限 |

所有数据均为本地演示或测试夹具。未部署到生产实例，未测真实手机、全量新闻吞吐和真实外部 Agent。匹配采用同页关键词规则，多页转载同一份材料仍需人工核实。兼容旧版直接审核接口，只有新版试填审批会保留试填摘要。

## 复测

请在准备好测试依赖的源码根目录执行。PostgreSQL 复测需要临时数据库工具和驱动。

```bash
python -m pytest -q tests/test_wiki*.py tests/test_workspace92.py tests/test_country_directory.py
python -m pytest -q tests --ignore-glob='tests/test_wiki*.py'
python tools/run_postgres_test_server.py -- python -m pytest -q tests/test_postgres_integration.py
python tools/check_wiki_editions.py
python tools/wiki_inbox_preview.py --templates-demo
```

[使用指南](../../WIKI-TEMPLATES-1.1.md) · [分版任务表](../../News2Douyin-版本任务表.md)

在 ZIP 解压后的工程根目录运行 `sha256sum -c SHA256SUMS.txt` 可检查完整性。
