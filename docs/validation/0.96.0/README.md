# Wiki 关联研究验证记录 · 0.96.0

2026 年 12 月 16 日。使用隔离目录、虚构业务记录、临时数据库和本机回环服务。未读写实际生产或用户正在测试的目录。

| 项目 | 验证结果 |
|---|---|
| 既有项目回归 | 本次开发期间先启动原有测试集。2,105 项通过，610 项跳过，21 条警告。跳过项不计入通过数 |
| 最终 Wiki 与工作区专项 | 73 项通过，4 条警告。含 20 项新增用例，另有部分与原有回归重叠。验证待审隔离、接受后可见、重名、循环、方向、层级、截断、单字和多词检索、链接安全、历史定位、网页与 MCP 一致性 |
| PostgreSQL | 14 项原有集成测试通过，1 条警告。另在临时 PostgreSQL 16.2 上验证新索引的来源搜索与关系查询 |
| 0.95 升级 | 旧版写入 2 页、3 个历史版本和 1 个待审任务。独立安装 0.96 wheel 后，原页与来源可用，待审内容未进入索引。手动合并后可检索第 3 页。重启后历史、裁决和索引仍可用。收件箱两轮扫描后恢复已完成状态 |
| MCP | Python MCP SDK 1.30.0 分别连接两个角色。验证 11 和 12 个可见工具，调用 wiki_context、wiki_graph 和 wiki_get_page 按版本比对原文 |
| 浏览器 | Chromium 1366 和 390 像素宽度无页面横向溢出。验证图节点、缩放、全屏与 Esc、两层展开、换中心、检索、空结果、历史高亮回查和两种文件下载 |
| 小规模参考 | 临时 SQLite 中构造 1,200 个结构相近的短页和 1,200 条边。包含一个指定代码和通用词的查询，首次建索引并查询约 1.22 秒，后续 20 次查询中位数 108 毫秒。指定代码排第一，结果保留了关联页。数值仅描述该次本地演练 |

模型服务、真实 RunDesk、跨机器挂载与大规模异构语料未联调。当前实现不依赖向量服务和外部图数据库。没有使用真实进出口数据。

## 复测

```bash
python -m pip install -e ".[dev,research,assets]"
python -m pytest -q tests/test_wiki_explore.py tests/test_wiki_agent.py tests/test_wiki_inbox.py tests/test_wiki93.py tests/test_wiki_mcp.py tests/test_workspace92.py
python tools/wiki_inbox_preview.py --research-demo
```

[使用指南](../../WIKI-EXPLORE.md)
