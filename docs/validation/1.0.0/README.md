# News2Douyin 1.0.0 验证记录

2026 年 12 月 16 日。在 Linux 与 Python 3.12 环境使用临时数据。以下各轮测试范围有重叠，不合计。

| 范围 | 结果 |
|---|---|
| 开发期间的全项目回归 | 2,159 项通过，610 项跳过，21 条警告。启动时新增分支用例尚未收集，由专项测试覆盖 |
| 最终 Wiki、工作区与国家目录专项 | 119 项通过，4 条警告。覆盖 10 个新增分支用例 |
| 临时 PostgreSQL 16.2 | 14 项集成测试通过。另实跑分支发现与重扫、Agent 提议、人工采纳、批次撤回后提议失效，原有过账与模板仍可用 |
| SQLite 安装包升级 | 先用 0.99.0 建立原文、问题、主张、裁决和过账，再用 1.0.0 扫描与建题。重启后父子关系和旧过账保留，同一批线索未再次建题 |
| Chromium | 在宽 1366 与 390 像素的视口检查列表与审核页。实测扫描、错误输入后保留表单、采纳、从子问题回查父问题、退回 Agent 提议。未见整页横向溢出或脚本报错 |
| Wiki MCP | 使用客户端 SDK 初始化只读与提案角色，核对 14 和 17 个工具，检索上下文和主张，实跑分支提议、重试与读取。无授权的写入和裁决请求在专项测试中被拒绝 |
| 本地规则扫描 | 临时生成 1,200 张页面，甲国与乙国各 600 页。甲国匹配 600 页，75 个缺页目标各有 8 份依据。每次最多更新 50 项，三次依次为 50、25、0。正式问题库仍是一个父问题 |

覆盖同名歧义、代码块、未审核草稿、关系记录缺少来源列表、过期提交、重复扫描、重复采纳、父问题换对象、匹配词变动、缺页补齐、资料撤回和审核冲突。模拟 Agent 及 SDK 客户端仅验证接口，不涉及真实模型推理、RunDesk 派发或生产库操作。上述页面数量不代表新闻全量吞吐能力，浏览器测试也未覆盖真实手机硬件。

## 复测

请在准备好测试依赖的源码根目录执行。PostgreSQL 复测需要临时数据库工具和驱动。

```bash
python -m pytest -q tests/test_wiki*.py tests/test_workspace92.py tests/test_country_directory.py
python tools/run_postgres_test_server.py -- python -m pytest -q tests/test_postgres_integration.py
python tools/check_wiki_branches.py
python tools/wiki_inbox_preview.py --branches-demo
```

[研究分支操作指南](../../WIKI-BRANCHES-1.0.md) · [分版任务表](../../News2Douyin-版本任务表.md)

在 ZIP 解压后的源码根目录运行 `sha256sum -c SHA256SUMS.txt` 可检查完整性。
