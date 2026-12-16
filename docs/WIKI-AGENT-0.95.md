# Wiki 目录 Agent 使用指南 · 0.95.0

目标是让一次导入能回答三个问题。哪些材料读到了，哪些内容有了新证据，还有哪些判断要由人来做。

## 先试一批模拟材料

在源码根目录、Python 3.10 以上的独立环境中执行以下命令。已有服务环境可以直接更新。也可安装 release-0.95.0 中的 wheel。解析电子 PDF、HTML 时可改用 `python -m pip install -e ".[research,assets]"`。

```bash
python -m pip install -e .
python tools/wiki_inbox_preview.py --agent-demo
```

打开 [收件箱](http://127.0.0.1:18087/wiki/inbox)，点「查看裁决项」。这次导入有说明、港口记录、另一份复核记录、字幕和一个占位视频，共 5 个文件。所有数字均为模拟。

1. 运输方式和原文摘录各生成一页。两份记录对同一时间的到货量分别写了 1,500 和 1,350 箱，系统将这一页交给人核对。字幕中的销售量 1,200 箱没有混入到货量。
2. 点「进入逐页裁决」，查看来源和草稿。可保留原文、采用草稿或手动合并。没有原页时保留原文表示放弃新建。
3. 填写理由并保存。回到收件箱，点「查看报告」。蓝色页名打开本次写入的历史版本。退出预览会清理整个示例目录。

[裁决前](validation/0.95.0/pending95-1366.png) · [裁决后](validation/0.95.0/report95-1366.png) · [另一组资料的 Agent 草稿](validation/0.95.0/example-page.md)

## 日常使用

服务使用原有启动方式和数据目录。升级无需增加数据库表，保留数据库与 wiki、wiki-jobs、wiki-inbox 目录并一起备份。首次试用可从全新的目录开始。单独试用真实文件时，在两个终端中分别运行以下命令。已启动正式服务时只需运行第二条，并替换为**同一份数据**在 Agent 机器上可见的根目录。

```bash
python tools/wiki_inbox_preview.py --storage-root runs_v7
news2douyin-wiki-agent watch --root runs_v7
```

- 把一批文件放到 `runs_v7/wiki-inbox/专题名/`。顶层文件也可以独立成任务。可放入说明.md，写清统计时间、研究问题和希望保留的不同说法。完成复制后等两次扫描，点击「开始导入」。
- watch 默认每 5 秒查看一次已提交的共享目录任务，按任务逐个处理。命令不会创建导入任务，也不会接管服务派给 RunDesk 的任务。只想试一个任务时可用 `news2douyin-wiki-agent once --root runs_v7`。指定某条用 `--job 任务号`。任务号在收件箱记录中。
- 正式环境不要同时启动独立预览指向同一目录。不同主机请共享 wiki-inbox、wiki 和 wiki-jobs 三个目录，保留相同文件名、层次与修改时间，原件和正式 Wiki 对 Agent 只读。服务对 Wiki 和任务目录可写。Agent 只需写自己的任务目录和读取对应的历史记录。挂载应支持独占创建和原子改名。不要把服务凭据、数据库或其他应用目录提供给 Agent。
- 二次导入时，将新资料放回原专题目录，等「导入更新」出现。原样重投不会重复排队。变更检测依赖元数据，请避免保留旧时间戳原地替换同尺寸文件。

## 选择整理方式

| 方式 | 工作内容 | 写入前的核对 |
|---|---|---|
| 本地规则，默认 | 将规定字段的表格归成专题卡，其余正文按出处摘录，说明文件也是摘录 | 无分歧的新页可按现有规则写入。旧页修订、同口径多值和部分读取的证据需要核对 |
| RunDesk 或其他 Agent | 通过 prepare 读取上下文，可用插件补证，归纳事实、推断和研究问题，再用 deliver 交付 | 通过 deliver 提交的页面都要人审 |
| 指定模型端点 | 显式将经过筛选的证据和旧页发送给兼容 Chat Completions 的模型，要求返回 JSON | 模型草稿都要人审。无效引用、格式错误或服务失败不自动降级 |

同一任务选一种。与 0.94 的 [MCP 交付](WIKI-MCP.md) 仍然兼容。准备走 MCP 时遵循任务中 mcp_delivery 的规则，不走本客户端的目录交付。原来的手写目录协议也仍可使用，其审核规则见 [目录协议](WIKI-INBOX-AGENT.md)。

### 外部 Agent 和转写插件

在 Agent 机器安装本版，运行 `news2douyin-wiki-agent guide` 可读取[随包说明](../src/news2douyin/wiki_agent/SKILL.md)。RunDesk 仍按原方式配置研究助手和 NEWS2DOUYIN_WIKI_AGENT_ROOT。任务描述提示如何使用命令，需确保所选执行环境能运行该命令。

```bash
news2douyin-wiki-agent prepare --root ROOT --job JOB
news2douyin-wiki-agent extend --root ROOT --job JOB --plan SEGMENTS.json
news2douyin-wiki-agent deliver --root ROOT --job JOB --plan PLAN.json
```

将 ROOT 和 JOB 替换为共享根目录和实际任务号。第二条仅在需要插件证据时执行。举例说，Agent 可以先用自己的语音转写工具生成下方数据。name 必须与 context.json 的 files 中某条记录完全相符，每片不超过 2,400 个字符。应用不会启动转写进程或执行目录里附带的脚本。

```json
{"job_id":"JOB","plugin":"语音转写","segments":[
  {"name":"节前到港模拟档案/值班口述.wav","position":"00:00:15–00:00:21","text":"实际转写的原文"}
]}
```

extend 返回新增编号，Agent 应重读 context.json。插件片段仅用于本次任务，后续需重新提供。按照[示例上下文](validation/0.95.0/example-context.json)和[示例计划](validation/0.95.0/example-plan.json)准备计划。示例编号仅用于说明。必须用本任务的编号、证据和正文。服务验证引用编号属于本批、路径与大小合法，事实能否从引用中推出仍须人工判断。

### 可选模型端点

仅在你已授权模型服务接收本批内容的环境启用。默认不启用。命令行使用完整地址，只支持 HTTPS 或本机回环 HTTP。需要鉴权时在 Agent 进程的环境变量 NEWS2DOUYIN_WIKI_AGENT_API_KEY 配置，不从应用令牌或资料读取。

```bash
news2douyin-wiki-agent once --root runs_v7 --job JOB --model MODEL --endpoint http://127.0.0.1:8000/v1/chat/completions
```

发送内容包括任务号、相对文件名、变动清单、证据、历史决定及相关旧页，可能含敏感资料。相关页通过路径、标题文件名和原文匹配选取，最多 12 页、共 36,000 字符。发送上下文超过 96,000 字符会停止。建议先在隔离目录用模拟数据验证服务。外部模型的事实质量和上下文窗口由所选服务决定。

## 文件与增量规则

- 本地支持 Markdown、TXT、CSV、TSV、JSON、JSONL、NDJSON、SRT、VTT。文本文档优先 UTF-8，兼容部分 GB18030。电子 PDF 和 HTML 需安装上述扩展。扫描件和影音需要另行 OCR、转写或插件。只有同名字幕时只引用字幕，不能证明原始影音内容。压缩包不自动解压。
- CSV 或 JSON 记录使用 `主题,指标,口径,数值`，口径可选。也接受 topic / field / scope / value 或 subject / predicate / scope / object。用口径写明时间、对象和单位。相同主题、指标和口径出现不同字符串值就提示核对。系统不做单位换算、同义词消歧或因果判断。
- 每批最多 2,000 个文件。读取上限为单个 8 MiB、合计 32 MiB、每份 PDF 前 60 页、总计 800 片段和 120,000 个正文字符。每页至多 100 个证据编号。普通摘录达到上限自动分页，单个结构化主题超限需拆分或请 Agent 归纳。缺口和读取失败写入报告。全批不可读时本地模式标记失败，分步模式允许先补插件片段。
- 对可读原件计算 SHA-256，内容未变时复用成功提取的片段，仍需要读取文件核对哈希。未解析的二进制文件只做元数据比较。规则模式按页比较证据编号，未变的页不会重新提交。删除来源只在报告提示，不自动删页。上轮已裁决的内容进入下轮上下文。外部 Agent 自行判断哪些页面需要修改。

## 结果与故障处理

每个任务在 `wiki-jobs/JOB/` 下保留 context.json、agent-report.json、report.md。处置后可读 decisions.json 和 summary.md。summary.md 反映逐页处理结果并附原始报告，仍有未裁决页时标为处理中。没有新提案时交 unchanged.json，不创建版本。任务目录有原文片段和历史决定，按原件相同权限管理。

若进程中断，先核实原领取者已退出。尚未交付的本客户端任务可用 `once --resume` 或 `prepare --resume` 并指定 --root 和 --job。若仍有 .wiki-agent.lock，请管理员确认该任务确实没有写入者后再移除这一把锁。已有部分清单时先检查结果，必要时使用 `abort --root ROOT --job JOB` 结束本工具领取的未交付任务，从收件箱重试。显示“待核对”的 RunDesk 任务不自动重发。以上命令均以 news2douyin-wiki-agent 开头。
