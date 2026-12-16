# News2Douyin 1.2.0 验证记录

2026 年 12 月 16 日。在 Linux 与 Python 3.12 上使用临时数据验证。各组范围有交集，结果分别列示。

| 范围 | 结果 |
|---|---|
| Wiki、工作区、国家目录、国别观察、焦点 MCP 及阅读导航 | 144 项通过，3 项因未启用 PostgreSQL 跳过，4 条警告。8 个新增国别规划用例均通过 |
| 临时 PostgreSQL 16.2 | 国别观察、阅读导航、焦点 MCP 和数据库集成共 27 项通过，1 条警告，包含前一轮跳过的 3 项。另实跑规划叠加、旧主张撤回后复核、单国目标撤销及恢复 |
| 目录覆盖 | 249 个国家和地区 × 5 个内置领域，共 1,245 个规划单元。逐一校验 22 道内置题在全部对象下的 5,478 组建题参数。给智利工业体系预设单国重点后排序靠前，撤销后恢复共同目标，问题数始终为零 |
| 安装包升级 | 在独立 Python 进程中，用 v1.0 建立原文、主张裁决、过账、模板和乙国问题。用 v1.1 修订并为丙国建题。切换至 v1.2 保存跨国规划、再次重启。原有 3 题和核对记录完整保留，乙国、丙国仍分别指向模板第 1、2 版 |
| Chromium | 在宽 1,366 与 390 像素的视口检查矩阵、单元格、编辑、影响预览。实测建题时预选缺失项、预填深度与优先级，保存、撤销、恢复和按复核状态筛选。检查的页面没有整页水平溢出或脚本报错 |
| Wiki MCP | 使用客户端 SDK 初始化只读与提案角色，核对 14 和 17 个工具，检索上下文、主张与分支，提交和重试分支及主张提议。未开放规划写入权限 |

专项用例覆盖多人并发提交、过期预览、跨域请求、成员变化、名称中包含顿号、资料改版、上海日期跨午夜、到期复核、重新确认和原记录不变。旧分支用例改为核对完整内置模板目录，以适应从 2 个领域扩充到 5 个领域。

本次为相关模块专项验证，未重跑项目全部测试。临时数据库和虚构材料无法反映生产负载，浏览器模拟窄屏也没有覆盖真实手机。未连接生产库、外部模型和 RunDesk。

## 复测

请在准备好测试依赖的源码根目录执行。数据库复测还需要临时 PostgreSQL 工具和驱动。

```bash
python -m pytest -q tests/test_wiki*.py tests/test_workspace92.py tests/test_country_directory.py tests/test_focus_mcp.py tests/test_world_reading_navigation.py tests/test_country_observation.py
python tools/run_postgres_test_server.py -- python -m pytest -q tests/test_country_observation.py tests/test_world_reading_navigation.py tests/test_focus_mcp.py tests/test_postgres_integration.py
python tools/check_country_plan.py
python tools/wiki_inbox_preview.py --country-plan-demo
```

[使用指南](../../WIKI-COUNTRY-PLAN-1.2.md) · [分版任务表](../../News2Douyin-版本任务表.md)

在 ZIP 解压后的工程根目录运行 `sha256sum -c SHA256SUMS.txt` 可检查完整性。
