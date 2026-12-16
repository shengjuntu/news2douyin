# News2Douyin 0.99.0 验证记录

2026 年 12 月 16 日。在 Linux 与 Python 3.12 环境使用临时数据。以下各轮测试有重合，不合计。

| 范围 | 结果 |
|---|---|
| 开发期间全项目回归 | 2,151 项通过，610 项跳过，21 条警告。开始收集时未包含本轮新增的主张测试 |
| 最终 Wiki、工作区与国家目录专项 | 109 项通过，4 条警告。覆盖 8 项新增主张测试 |
| 临时 PostgreSQL 16.2 | 14 项集成测试通过。另实跑提案去重、采纳、过账、模板推广、批次撤回和失效复核 |
| SQLite 安装包升级 | 先用 0.98.0 建立原文、问题与人工核对，再用 0.99.0 读取、提交主张、裁决和过账。重启后保留两次判断。修改原文后触发复核 |
| Chromium | 在宽 1366 与 390 像素的视口检查列表、并排对照、冲突输入、合并过账、选择原文和模板审核。未发生整页横向溢出或脚本报错 |
| Wiki MCP | 使用客户端 SDK 初始化只读与提案两种角色，验证 13 与 15 个工具、问题查询、引文检索、主张列表、主张详情及重复提案 |
| 指南核验 | 直接执行示例 JSON，识别为重复引文。按演示选取通告、执行表和计征日期完成过账，撤回执行表后两项裁决与一个研究问题需复核 |

额外检查了同名对象、跨年口径、推断与事实、精确偏移、跨问题引用、并发重放、过期提交、来源变更、原文可追溯性及模板采纳后重复应用。未接触生产库。未做全量新闻规模下的并发压测，未对接实际 RunDesk、远程模型或真实手机硬件。

## 复测

请在准备好测试依赖的源码根目录执行。PostgreSQL 复测需要临时数据库工具和驱动。

```bash
python -m pytest -q tests/test_wiki*.py tests/test_workspace92.py tests/test_country_directory.py
python tools/run_postgres_test_server.py -- python -m pytest -q tests/test_postgres_integration.py
python tools/wiki_inbox_preview.py --claims-demo
```

演示步骤见 [主张归并与合并过账](../../WIKI-CLAIMS-0.99.md)。完整 ZIP 解压后可在源码根目录运行 `sha256sum -c SHA256SUMS.txt` 复查文件。
