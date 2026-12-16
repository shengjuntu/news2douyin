# News2Douyin 0.98.0 验证记录

2026 年 12 月 16 日。在 Linux 与 Python 3.12 环境使用临时数据。以下各轮测试有重合，不合计。

| 范围 | 结果 |
|---|---|
| 开发期间全项目回归 | 2,139 项通过，610 项跳过，21 条警告。启动时新增测试尚未全部写完 |
| 最终 Wiki、工作区与国家目录专项 | 101 项通过，4 条警告。包含 12 个知识体系用例 |
| 临时 PostgreSQL 16.2 | 14 项集成测试通过。另实跑模板重放、核对、等待唤醒、两页批次撤回、复核和重扫 |
| SQLite 安装包升级 | 先用 0.97.0 建库，保存原文和问题。再用 0.98.0 读取、确认、创建模板问题，并用新进程验证重启后保留记录，改版后可查看旧原文 |
| 浏览器 | Chromium，1366 和 390 像素宽。实测矩阵、单元格、阅读器、目录定位、Markdown 源码、字号、专注模式、页面链接、带入核对、搜索保留选择与笔记、模板应用。未发现整页横向溢出 |
| Wiki MCP 兼容性 | 使用客户端 SDK 验证只读与提案两种权限下的工具列表、上下文检索、关系图和历史正文引文。未连接外部 Agent |

重点检查了目录内 249 个名称、括号和顿号、模板重放、已有本地编辑、过期提交、并发确认、未审稿隔离、撤回失效、重名跳转和跨范围取证。未接触生产库，未做真实日采集量级的压测或真实手机硬件验收。

## 复测

在准备好测试依赖的源码根目录执行。PostgreSQL 复测需要临时数据库工具及驱动。

```bash
python -m pytest -q tests/test_wiki*.py tests/test_workspace92.py tests/test_country_directory.py
python tools/run_postgres_test_server.py -- python -m pytest -q tests/test_postgres_integration.py
python tools/wiki_inbox_preview.py --atlas-demo
```

演示步骤见 [知识体系与阅读器](../../WIKI-ATLAS-0.98.md)。包内 SHA256SUMS.txt 可在源码根目录用 `sha256sum -c SHA256SUMS.txt` 复查。
