# News2Douyin 1.16.0

从事件雷达看今天的新闻。要跟踪几个月的问题，放在专题研究。需要查来龙去脉，打开知识库。选题、稿件、成片和外贸周报都在创作中心。

| 入口 | 日常用法 |
| --- | --- |
| 事件雷达 | 世界态势、每日精选、每日财经、中文关注。回查全球事件线索、已整理事件、采集候选与原始新闻请用“事件库” |
| 专题研究 | 从“我的专题”打开长期关注的对象。针对某个问题新建研究项目。市场和出口线索集中在“贸易观察” |
| 知识库 | “我的知识”看更新、查卡片。“知识体系”按国家与领域找缺口。“知识发现”汇集报道和补查建议。“待我处理”核对依据、处理冲突和导入修改 |
| 创作中心 | 继续选题、编辑初稿、查找视频和制作交接。外贸周报有单独入口 |

### 安装与升级

建议在隔离环境先试用。使用 Python 3.10 或更高版本，在解压后的项目根目录执行以下命令。首次安装会安装依赖。已有部署请保留原来的扩展依赖、数据库连接、工作目录与启动参数。

```sh
python -m pip install ./release-1.16.0/news2douyin-1.16.0-py3-none-any.whl
news2douyin-server --help
```

使用源码开发时可在项目根目录执行 `python -m pip install -e ".[dev]"`。正式升级前备份数据库、运行配置与存储目录。正式部署继续使用 PostgreSQL。重启原服务，默认端口 18080。采集及运维设置在右上角的运行管理。此轮沿用 1.9 的数据结构。旧网址和管理操作仍可用。

### 用越南走一遍

1. 从“知识库 → 知识体系”进入越南，展开政府机构，选择已有问题或从模板建题。
2. 设置单国重点，在“知识发现”安排并保存包含本题的当日计划。从问题旁进入“补充研究”。
3. 按 [KnowledgeProbe 接入指南](docs/KNOWLEDGE-PROBE.md) 配置并批准。先在 KnowledgeProbe 核对引文，再回到原任务同步、预览、送审。默认关闭真实派发。
4. 打开“待我处理”逐条核对。采纳后点“形成或打开初稿”。切回“创作中心”继续编辑。未核实问题单独展示，撤回不会改写已有稿件。

[分版计划](docs/News2Douyin-UI-Roadmap-v1.10-v1.16.md) · [验收记录](docs/validation/1.16.0/README.md) · [更新日志](CHANGELOG.md)

## 历史版本说明

以下记录沿用当时的界面名称。新入口以本页顶部为准。

# News2Douyin 1.9.0 · 研究成果

打开「知识库 → 研究成果」查看运行回执，核对出处与分歧。人工过账会同步写入版本化证据、主张裁决和深度核对。可在保留有效结论的同时标记待补查事项。账单按尝试号单独登记，撤回材料不冲销费用。

运行 `python tools/wiki_inbox_preview.py --feedback-demo`，打开 [本机成果演示](http://127.0.0.1:18087/wiki/feedback)。示例使用隔离目录、虚构报告和模拟账单。真实派发默认关闭。

[升级与使用指南](docs/WIKI-FEEDBACK-1.9.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.9.0/README.md)

## News2Douyin 1.8.0 · 研究任务派发

「知识库 → 任务派发」只接受今日联合计划中经人批准的题目。Agent 用独立 MCP 领取，服务端先检查版本、点数与并发，再提交 RunDesk。保存计划不会执行，真实派发默认关闭。

运行 `python tools/wiki_inbox_preview.py --dispatch-demo`，打开 [本机派发演示](http://127.0.0.1:18087/wiki/dispatch)。演示只用临时数据和内置模拟队列。已安装 RunDesk 可执行文件和可选 MCP Python SDK 时，还可用随包检查工具启动独立的 RunDesk 演示实例做端到端验证。

[升级与使用指南](docs/WIKI-DISPATCH-1.8.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.8.0/README.md) · [Wiki MCP](docs/WIKI-MCP.md)

## News2Douyin 1.7.0 · 调度回放

打开「知识库 → 调度回放」，把同一批历史候选分别按单国纵深、跨国横向和联合调度重排，再对比固定配额与动态借用。点击日期查看哪些题目被选中或让出名额。页面可导出逐日 CSV 和包含所选日期全部候选的 JSON。

v1.7 起保存联合计划时同步保存候选快照。旧版只有入选清单的日期仍能下载，不能还原当日落选题，回放时会排除。回放不改动 Wiki，不派发研究任务。

在已安装依赖的源码根目录运行 `python tools/wiki_inbox_preview.py --replay-demo`，打开 [七天模拟回放](http://127.0.0.1:18087/wiki/research-replay)。演示只用临时数据，退出后自动清理。

[升级与使用指南](docs/WIKI-REPLAY-1.7.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.7.0/README.md) · [Wiki MCP](docs/WIKI-MCP.md)

## News2Douyin 1.6.0 · 联合预算

打开「知识库 → 联合预算」，给全部已规划的国家和领域分配一份预算。可以给长期研究留出最低额度，限制事件复核用量，允许借用余量，并给连续暂缓的题加分。筛选某个国家只改变展示。保存一份联合计划不会派发任务，也不改动原有分领域清单。

运行 `python tools/wiki_inbox_preview.py --budget-demo`，打开 [20 点预算的演示](http://127.0.0.1:18087/wiki/research-budget)。用 `--budget-demo quiet` 或 `--budget-demo sparse` 分别观察安静日和长期研究可排题目较少的情况。三个场景都使用临时数据。

[升级与使用指南](docs/WIKI-BUDGET-1.6.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.6.0/README.md) · [Wiki MCP](docs/WIKI-MCP.md)

## News2Douyin 1.5.0 · 事件复核

在「知识库 → 任务试排」查看哪些问题因新报道、官方公告或 TradeView 关税变化需要提前复核。点「对照原计划」比较同样范围和预算下的两个顺序。「事件影响」展示依据，「顺序变化」也列出让出名额的问题。有效期结束后，下一次试排恢复原有规则。原规划和保存过的清单保持不变。

在装好依赖的源码根目录运行 `python tools/wiki_inbox_preview.py --event-demo`，打开 [4 点预算的演示](http://127.0.0.1:18087/wiki/research-tasks?budget=4)。示例中的车厘子关税、新闻和公告均为虚构数据。离线试用无需 TradeView 连接。升级时如果试排页列出旧批次，逐日点击「重新整理」即可补建近期事件索引。

[升级与使用指南](docs/WIKI-EVENTS-1.5.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.5.0/README.md) · [Wiki MCP](docs/WIKI-MCP.md)

## 1.4.0 · 每日增量

进入「知识库 → 每日增量」，选一天，整理已经入库的每日精选、世界态势、事件雷达、焦点和 Wiki 资料。查看报道从何而来、命中哪个问题或形成哪道待审建议。重复整理相同资料沿用原批次。

运行 `python tools/wiki_inbox_preview.py --daily-demo`，打开 [每日增量](http://127.0.0.1:18087/wiki/daily)。虚构案例把十条来源记录归并成三组，可体验审核后重新整理及回查原批次。演示只用临时数据库。正式服务的定时整理默认关闭。

[升级与使用指南](docs/WIKI-DAILY-1.4.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.4.0/README.md) · [Wiki MCP](docs/WIKI-MCP.md)

## 1.3.0 · 研究任务试排

进入「知识库 → 任务试排」，在同一预算下比较单国纵深与跨国横向方案。候选来自国别规划缺口、到期或失效的核对记录以及尚未裁决的主张分歧。能看到入选和暂缓的原因，按领域保存一份清单供讨论。

运行 `python tools/wiki_inbox_preview.py --research-tasks-demo`，打开 [研究任务试排](http://127.0.0.1:18087/wiki/research-tasks)。虚构案例用 9 点预算比较甲国的 3 道题和三国的 4 道题。演示使用临时数据库。正式升级前成套备份数据库、配置、数据目录。

[升级与使用指南](docs/WIKI-RESEARCH-TASKS-1.3.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.3.0/README.md) · [Wiki MCP](docs/WIKI-MCP.md)

## 1.2.0 · 国别研究规划

在「知识库 → 国别规划」按国家与领域设置最低目标。可为整个目录、指定国家组和单一国家设定优先级、目标深度与复核周期。点击矩阵格子查看要求来自哪条规划，以及哪道题缺资料或到了复核日。

运行 `python tools/wiki_inbox_preview.py --country-plan-demo`，打开 [国别研究规划](http://127.0.0.1:18087/wiki/country-plan)。演示只用虚构材料和临时数据库。正式升级前请成套备份数据库、配置、数据目录。

[升级与使用指南](docs/WIKI-COUNTRY-PLAN-1.2.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.2.0/README.md) · [Wiki MCP](docs/WIKI-MCP.md)

## 1.1.0 · 跨国试填与模板版本

进入「知识库 → 知识体系 → 模板提议与版本」。用各国现有 Wiki 页面试填同一道题。逐页核对后，选择仅留本地，或发布通用模板并勾选需要建题的国家。修订、回退或停用都保留已建问题和结论。

运行 `python tools/wiki_inbox_preview.py --templates-demo`，打开 [模板提议与版本](http://127.0.0.1:18087/wiki/claims/templates)。演示只用虚构材料和临时数据库。升级前请成套备份数据库、配置和数据目录。

[升级与使用指南](docs/WIKI-TEMPLATES-1.1.md) · [分版任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/1.1.0/README.md) · [Wiki MCP](docs/WIKI-MCP.md)

## 1.0.0 · 研究分支

这一版只交付本地研究分支。新版本安排见 [分版任务表](docs/News2Douyin-版本任务表.md)。知识生长、国别研究调度、日常采集与主动研究的平衡各有独立版本和验收案例。

在「知识库 → 知识体系 → 研究分支」选择父问题，扫描已同步的 Wiki 页面，审核缺页线索或 Agent 提议。采纳后可从子问题追溯父问题与原始依据。已有模板、主张裁决、过账和调度试排仍可用。

运行 `python tools/wiki_inbox_preview.py --branches-demo`，打开 [研究分支](http://127.0.0.1:18087/wiki/branches?q=1)。演示只用虚构材料和临时数据库。正式升级前备份配置、数据库和完整数据目录。

[升级与使用指南](docs/WIKI-BRANCHES-1.0.md) · [Wiki MCP](docs/WIKI-MCP.md) · [验证记录](docs/validation/1.0.0/README.md)

## 0.99.0 · 主张归并与合并过账

从「知识库 → 主张归并」对照不同批次的说法。可在阅读器摘录原文，也可让 Agent 通过 MCP 提交待审主张。人工裁决后，为同一个问题选取多项已采纳主张，写下综合判断再确认深度。发生新的分歧时可沿裁决追溯原文。

运行 `python tools/wiki_inbox_preview.py --claims-demo`，打开 [主张归并](http://127.0.0.1:18087/wiki/claims)。案例使用临时目录中的虚构数据。升级时请成套备份配置、数据库和完整数据目录。

[升级与使用指南](docs/WIKI-CLAIMS-0.99.md) · [Wiki MCP](docs/WIKI-MCP.md) · [版本任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/0.99.0/README.md)

## 0.98.0 · 知识体系与 Markdown 阅读器

在「知识库 → 知识体系」选择国家和问题。点覆盖矩阵中的单元格，沿 Wiki 双向链接阅读资料，把依据带回问题，确认研究深度。引用版本变化后，相关问题进入复核范围。沿用研究调度、收件箱和现有数据目录。

运行 `python tools/wiki_inbox_preview.py --atlas-demo`，打开 [知识体系](http://127.0.0.1:18087/wiki/atlas)。示例来自临时目录。正式升级前请成套备份配置、数据库和完整数据目录。

[升级与使用指南](docs/WIKI-ATLAS-0.98.md) · [版本任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/0.98.0/README.md)

## 0.97.0 · 研究调度与导入撤回

「知识库 → 研究调度」登记问题、用已同步 Wiki 资料试排，按对象和领域筛选、追踪新匹配版本。可在收件箱预览整批撤回并重新导入。试排不派发模型任务。

运行 `python tools/wiki_inbox_preview.py --schedule-demo`，打开 [研究调度](http://127.0.0.1:18087/wiki/schedule)。演示仅使用临时目录和虚构数据。升级前请成套备份数据库及数据目录。

[升级与使用指南](docs/WIKI-SCHEDULE-0.97.md) · [版本任务表](docs/News2Douyin-版本任务表.md) · [验证记录](docs/validation/0.97.0/README.md)

## 0.96.0 · Wiki 关联研究

在「知识库 → 关联研究」用国家、商品、机构或政策词搜索，选一页作中心，按方向和关系类型追踪一到两层。点摘录行号回查历史版本。网页可以导出 Markdown 和 JSON，MCP 新增 wiki_context 和 wiki_graph。

运行 `python tools/wiki_inbox_preview.py --research-demo`，打开 [关联研究](http://127.0.0.1:18087/wiki/explore)。示例仅用临时目录和模拟资料。升级保持现有目录与数据库，不增加表，也不修改已提交任务的格式。

[使用指南](docs/WIKI-EXPLORE.md) · [验证记录](docs/validation/0.96.0/README.md) · [MCP 连接](docs/WIKI-MCP.md)

## Wiki 目录导入

将一批资料放进共享数据目录的 wiki-inbox，在「知识库 → Wiki 收件箱」点「开始导入」。新增独立命令 news2douyin-wiki-agent，支持本地规则、外部 Agent 整理和可选模型端点。服务记录草稿、分歧、出处和人工决定。已有任务不会因升级自动开始执行。

快速体验可运行 `python tools/wiki_inbox_preview.py --agent-demo`，打开 [收件箱](http://127.0.0.1:18087/wiki/inbox)。示例使用虚构资料，在临时目录实跑本地规则，退出即清理。

[安装与运行](docs/WIKI-AGENT-0.95.md) · [示例草稿](docs/validation/0.95.0/example-page.md) · [验证记录](docs/validation/0.95.0/README.md)

## Wiki MCP

在「知识库 → 连接 Agent」查看本实例的连接地址和权限。可独立开启只读访问或读取与提案。通过 MCP 提交的修改全部进入「合并与裁决」。原有六个工作区、共享目录和旧任务兼容。

[连接、升级和示例](docs/WIKI-MCP.md) · [版本与存储](docs/WIKI-CORE-0.93.md) · [独立演示](WIKI-INBOX.md) · [目录导入协议](docs/WIKI-INBOX-AGENT.md)

体验内置的车厘子示例可运行 `python tools/wiki_inbox_preview.py --demo`，然后打开 [合并与裁决](http://127.0.0.1:18087/wiki/review)。数据为模拟，退出后清理。

「贸易政策 → 全市场发现」支持跨商品比较、按措施归组和首页未读推荐。配套 TradeView 5.37.0。[升级配置与四市场演练](docs/TRADE-POLICY.md)

「贸易政策 → 关税选题」可添加按进口方、伙伴、HS6 区分的监测任务，查看关税变化、核对贸易和企业线索，建立研究事项。请先接入 TradeView 5.37.0。[配套升级说明](docs/TRADE-POLICY.md)

在「事件雷达 → 世界态势 → 贸易政策」点「检查全部来源」，按商品、企业或文号回查中美公告和美国 CSL 变化。首次检查用于建立清单基线。[升级、监测计划与数据范围](docs/TRADE-POLICY.md)

在「焦点 → 持续研究」设定研究问题，查看新事件投递、来源核查和研究报告。外贸焦点可选将有出处的结果纳入周报。[配套升级与验收](docs/STANDING-RESEARCH.md)

在「事件雷达 → 已整理事件」可以从列表切换到关系图，按当前筛选查事件，也可以用中文查询报道、人物和机构的关联。[关系图查询](docs/GRAPH-EXPLORER.md)

「研究工作台 → 外贸周报」按事件跟踪中国出口相关变化，每周六北京时间 18:00 起生成可编辑、可导出的周报。「原始资料参考」集中列出政策、贸易观测及研究依据。[外贸周报](docs/EXPORT-WEEKLY.md)

「运行管理 → 后台运行概览」可查看采集结构与实际流量。在「运行管理 → 订阅与分发」查看逐条投递和按日选集。策略库支持上传 Python 过滤器、用近期资料试跑和发布固定版本。[策略库使用说明](docs/SUBSCRIPTION-STRATEGIES.md) · [升级与来源接入](docs/SOURCE-FLOW.md)

「事件雷达 → 世界态势 → 全球态势简报」可按日整理重要进展和地区概览，支持 Markdown 导出。[全球态势简报](docs/WORLD-BRIEF.md)

点击「事件雷达」进入[世界态势](docs/WORLD-RADAR.md)。首页先看报道升温和最近已发布的全球态势简报。点议题可以浏览进展时间线或查相似事件。每日精选可从同一导航按天打开。[每日财经](docs/DAILY-FINANCE.md)提供国际经贸与国内财经两个视图，并可进入深度研究。

在「事件雷达 → 世界态势 → 国家关系」查看中国对外货物贸易政策、各方机构行动和原文。支持按日回看和按伙伴筛选。[国家关系与历史回放](docs/COUNTRY-RELATIONS.md)

从「事件雷达 → 世界态势 → 语义地图」用一句话找进展，点中后可以查看报道、相似事件，并往前后几天追踪。在当前选择上可以要求模型按原文作答，或显式发起 RunDesk 深入研究。[语义搜索与地图](docs/SEMANTIC-MAP.md)

在已整理事件详情展开「商品与原文证据」，可为一段原文确认商品编号，或按商品查回已核对的事件。以铜为例，两个系统共用商品编号 `copper`。[商品证据与互通配置](docs/TRADE-VIEW-INTEROP.md)

可独立部署 TradeView，与本服务交换只读数据。配置后，事件页可以查看市场日线与事件窗口，TradeView 可以按日期查已整理事件及其报道来源。[互通配置与 API](docs/TRADE-VIEW-INTEROP.md) · [贸易数据需求与补数](docs/TRADE-NEEDS.md)

在「研究工作台 → 外贸周报 → 原始资料参考 → 政策原文与附件」可归档商务部或海关总署的一手公告及附件，并审核附有原文版本的商品关系。定时扫描由 `NEWS2DOUYIN_POLICY_SOURCES_AUTO` 控制。[政策证据与商品关系](docs/POLICY-EVIDENCE.md)

「事件雷达 → 热点 → 地缘风险」提供 GKG 日度报道升温与原文回查。[地缘风险与事件窗口](docs/GEORISK.md)

事件雷达的「热点」把近期冲突、重要会议、自然灾害和广泛影响事件按议题归并。可以查看两段时间的报道变化，核对原文，或者从议题建立焦点。[热点使用说明](docs/HOTSPOTS.md)

焦点页可按日期、分支和已读状态查看事件。在标题旁点「编辑过滤图」，可试算近 24 小时线索、保存规则或发起历史回溯。候选报道的筛选依据与后台收录进度可分别核对。[后台运行概览与0.72 升级](docs/UPGRADE-0.72.md)。从「焦点 → 过滤图与跟踪设置 → 连接 Agent」可查看独立的只读 MCP 地址，在 Agent 里按日期、国家和分类整理证据。[焦点与 Agent 接入](docs/FOCUS-MCP.md)
人物焦点可在「人物进展」切换日周视图、故事线及机构模板。[人物焦点说明](docs/PERSON-FOCUS.md)

在「焦点 → 焦点图谱」切换到「人物与组织」，可查看焦点材料中的人物关系。点人物看活动时间线，点关系核对原文。[焦点人物图](docs/TOPIC-TRACKING.md#焦点人物图)

在焦点图的「事件溯源」里输入一件事，归因模型会按节点提出可核查的前因假设。每条假设分别查找更早的相似事件，再结合关键词和原文筛选。可在节点上看到每条假设和命中数量。[查找前因](docs/CAUSAL-SEARCH.md)

事件雷达的「每日精选」可用于阅读和手动形成选题。旧版已发布的视频候选可通过原日期链接查看。[历史候选查询](docs/VIDEO-CANDIDATES.md)

向量服务可单独配置和验收。应用可兼容 vLLM 的 BGE-M3 向量端点，支持批量编码和输出维度检查。[配置和验收命令](docs/EMBEDDINGS.md)

每个焦点页内的「焦点图谱」展示该焦点收录的材料与关系，可以在图中查找节点、缩放并核对来源。

日报、焦点和人工整理可从共同候选层取材。WorldNewsAPI 在本地相关性筛选前登记本次取得的报道。从候选打开「整理事件」，可以新建事件或加入已有事件。新增语种可通过采集配置和信源映射接入。[候选与整理流程](docs/CANDIDATE-FLOW.md)

每天采用哪一种算法、最多选多少条、传给算法哪些参数，均可在同一个 TOML 文件中配置。支持独立安装 Python 策略包。插件能读取当日截止时全部可用候选，自行决定分组和入选顺序。默认使用原有的 `balanced` 策略，每日最多 100 条。[Top N 配置与插件开发](docs/TOPN-SELECTION.md)

在「每日精选」展开「为什么值得跟」，可查看新增的材料、来源与焦点关联。每期可把全部入选材料按推荐序号导出成一份 Markdown，交给 Codex 选题、核对原文和编排视频。[导出全部精选与验证选题质量](docs/DAILY-BRIEF.md)

可对任意一份可复现的日报，比较粗分类前移、同一行动归并，以及两项同时启用后的清单。命令导出四组比较、可交给 Codex 的实验版百条 Markdown 和离线盲评表。[百条对照用法](docs/SHORTLIST-TRIAL.md)

打开 `/radar` 阅读北京今天的进展，随时用当前已到的数据重新生成。可按国家、类别或来源分组，点击序号标记阅读位置，也可逐条译成中文。历史缺期与 GDELT 批次缺口可在 [日报管理](docs/DAILY-OPERATIONS.md) 中查看和补采。每条带来源和入选理由，可以进入选题工作台。[开发计划与使用说明](docs/DAILY-RADAR.md)

同一集团多家台站刊载同一条消息时，雷达保存原始报道链接，并按已核实的归属计算报道覆盖。升级后可用 `news2douyin-review compare-publishers` 在本地比较两版榜单。[来源计数与回放](docs/PUBLISHER-BREADTH.md)

日报可按日期导出评审包。打开随包生成的 `review.html`，逐条判断是否值得读、是否与同日另一条讲同一进展，再生成入选质量与落选抽样结果。使用方法见[日报评审](docs/DAILY-REVIEW.md)。

v0.33 使用三个连续日期的公开 GKG 归档复核了选题质量和转载归并效果。[查看三天回放及样本](docs/validation/0.33.0/PUBLIC-GKG-REPLAY.md)

官方事件可以沿报道找到来源，并分别查看近期新增和累计报道。安装可选的 `gdeltnews` 后，后台还会在 GDELT 分钟归档里寻找缺少原文的报道片段。使用方法与证据口径见[官方事件与 NGrams](docs/GDELT-EVIDENCE.md)。

填写描述后可预览本地规则，并编辑关注词和长期问题。后台按保存的范围回溯已有事件并归集新材料，保留收录依据和原文版本。旧版通过模型建立的焦点沿用已有判断方式，高级设置默认折叠。[焦点跟踪说明](docs/TOPIC-TRACKING.md)

通过综合、外交与军事冲突线索频道，以及事件列表和关系图查看新变化，用焦点持续积累知识，在研究工作台整理选题、开展研究与下载报告。

| 主入口 | 用途 |
| --- | --- |
| 事件雷达 `/radar` | 按配置生成可追溯线索，保留全球事件、本地事件和中文关注视图 |
| 焦点 `/focus` | 长期关注、知识纲要、未读变化、缺口和主动补查 |
| 研究工作台 `/workbench` | 选题、研究、回收站。研究可归档、恢复或在回收站永久删除 |
| 新闻库 `/articles` | 原始报道、全文检索、来源及不可变原文版本 |

全量采集接收 `/intake`、定向采集策略、执行记录、研究助手设置、知识处理状态与国家资料位于运行管理。

## 默认全量采集

服务启动后默认持续接收 GDELT GKG、Events、Mentions 的英文和跨语言六条流，不需要关键词、国家或语言筛选，也没有单批250条截断。各流首次从当前公告的最新批次开始；在尚未开始时可指定UTC历史起点。随后优先接收最新批次，按15分钟时段登记缺口。每流每四次处理给最早到期缺口一次机会，失败批次单独退避，429 尊重上游等待时间。在采集进度可分别查看最新归档、连续归档至和待补批次。

原ZIP和所有原始行保存在 `storage_root/intake/` 的档案与DuckDB接收库中，包括无标题、重复URL、非WEB引用和坏行。独立投影线程分批建立紧凑文档目录与官方Events/Mentions索引；默认不把每条发现都创建成本地研究事件或自动抽取任务。选定题材并取得正文后，再进入原有抽取/图/专题流程。采集、投影、抽取完成程度分别显示；没有标题/正文的版本标记“仅元数据，等待原文”。GKG本身不提供文章全文。

在 `/intake` 查看积压、原档校验、失败、暂停/继续，以及事后检索。这里的检索不改变接收范围。旧 `/profiles` 保留定向检索和单批样本测试，新建默认为GKG样本；样本关键词可空，完整接收使用 `/intake`。

正式架构为 PostgreSQL（事务/版本/任务）＋DuckDB 1.4 LTS（批量接收与查询）＋FalkorDB（关系投影）。未配置数据库连接时保留SQLite轻量兼容。使用一个应用服务进程管理本地DuckDB和原档；更换事务库不意味着可以把同一目录交给多个进程写入。接收器采用进程所有权锁，崩溃后恢复租约。模型慢时显示积压，当前不自动删除原档。

[长期架构与数据模型](docs/INTELLIGENCE-ARCHITECTURE.md) · [PostgreSQL部署、迁移与恢复](docs/POSTGRES-OPERATIONS.md) · [外部文档JSON Schema](docs/contracts/intake-document-v1.json)

## 查询与运行状态

0.24 将计数、分面、列表分页与原文读取分开：状态计数直接在数据库执行，列表先选择当前页需要的列，避免为计数或翻页装载全量正文和版本快照。雷达首屏先显示预览列表、选题和翻页入口，浏览器再独立调用 `GET /api/radar/facets` 加载精确统计。统计中显示“…”或“统计中”，失败可重试，不显示假0；每次请求精确查询，没有跨请求TTL缓存。完整正文和不可变版本仍在需要时读取。

`GET /api/database/queries` 仅从当前应用进程内存读取命名查询统计，便于比较雷达、新闻库和状态页的查询次数、游标执行耗时与错误；不记录 SQL、参数、新闻原文或连接凭证。统计随进程重启清零，最多保留128个近期名称，不能代替全局慢查询日志或页面端到端计时。连接池等待、数据库锁等待和 SQL 执行各自有独立配置；增大连接池不能代替缩小查询范围。配置、可选响应头和排查步骤见[查询性能运维](docs/QUERY-PERFORMANCE.md)。

接口还从引擎和连接池对象读取实际数据库类型及池状态，不获取数据库连接。历史查询和日报的读取索引在新建/完整迁移库建立；已有库须显式维护，普通启动不补建或自动ANALYZE。默认 `news2douyin-db-query-index` 只打印离线plan；确认停写维护窗口与容量后，可用 `--apply --analyze` 建索引并更新指定统计，详见[维护步骤](docs/QUERY-PERFORMANCE.md#已有数据库的读取索引)。

首屏与完整精确统计分别计时。异步读取改变首屏工作量，首屏耗时比值不能直接称为SQL总加速；游标执行时间也不等于浏览器等待时间。

## 安装与升级

Python 3.10+。先停止原服务，备份原数据库、运行目录与配置，然后在原环境安装：

```bash
python -m pip install --upgrade "./release-0.94.0/news2douyin-0.94.0-py3-none-any.whl[research,ngrams]"
```

从 0.57.0 或 0.57.1 升级后，在对应焦点上重建一次。所选日期内已采集的 World News API 等报道，也可以在匹配焦点后作为报道线索进入图谱。

从 0.56.1 升级可沿用现有数据库和归档。升级后进入相应焦点的「焦点图谱」，选一个日期范围并点「重建焦点图」。首次按报道反查官方事件时，后台会为 Mentions 建立精确检索所需的索引。

从 0.55.0 升级时沿用现有数据库、配置和归档目录。服务启动会为溯源历史轮次和归档校验建立新表。备份或迁移归档卷时，要包含根目录中的 `.news2douyin-volume`。旧归档第一次涉及补档核对时需要读取对应分区，较大的请求窗口会增加磁盘读取量。

源码安装使用 `python -m pip install '.[research,ngrams]'`。仅使用原有正文读取时可省略 `ngrams`。CLI与服务默认读取 `NEWS2DOUYIN_DATABASE_URL`，显式 `--db-url` 优先；两者都未设置时才使用SQLite兼容默认值。`postgresql://` 自动规范为 `postgresql+psycopg://`。原SQLite用户可沿用原启动参数；迁移到PostgreSQL需要先停服务，运行迁移工具，保持原 `storage_root` 和图实例。不要通过连到空库代替迁移。

## 必要服务与连接

新装正式服务从源码包根目录复制并编辑 `.env`，填写随机十六进制的 `NEWS2DOUYIN_POSTGRES_PASSWORD`、模型地址和持久目录，再启动完整服务。旧库升级须先按[迁移步骤](docs/POSTGRES-OPERATIONS.md)导入，最后启动app。

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"
docker compose --env-file .env -f deploy/production.compose.yaml up -d --build
```

正式Compose内置PostgreSQL 17、FalkorDB和一个应用进程，强制使用内部PostgreSQL；数据库没有宿主端口。HTTP默认仅本机 `127.0.0.1:18080`。DuckDB、ZIP与作品位于app持久目录，PG和图分别使用持久卷；生产镜像升级前应保留一致备份。容器中的 `127.0.0.1` 指向容器自己，模型/研究服务地址必须从app可达。

轻量使用可保留SQLite事务库。完整知识功能仍需要 FalkorDB；使用已有实例，或启动独立图服务：

```bash
docker compose -f deploy/falkordb.compose.yaml up -d
```

复制 `.env.example` 为 `.env`，按实际环境配置：

```dotenv
NEWS2DOUYIN_FALKOR_URL=redis://127.0.0.1:16379
NEWS2DOUYIN_GRAPH_PREFIX=n2d
NEWS2DOUYIN_EVENT_READER=model
NEWS2DOUYIN_LLM_DEFAULT_BASE_URL=http://你的模型服务:端口/v1
NEWS2DOUYIN_LLM_DEFAULT_API_KEY=你的密钥
NEWS2DOUYIN_LLM_DEFAULT_MODEL=你的模型名称
```

在 `/setup` 的「语言模型」查看通用、事件归因、焦点建图和焦点精筛四项实际配置，可分别检查连接。焦点建图默认沿用事件归因模型，焦点精筛默认沿用通用模型。已有 `.env` 可直接升级，变量对照和独立配置示例见 [模型配置升级说明](docs/LLM-CONFIG-UPGRADE.md)。

独立数据库使用独立图前缀；从SQLite完整迁移到PostgreSQL时保留原图实例和前缀。独立图Compose仅向本机开放图数据库和Browser，持久卷挂载到 `/var/lib/falkordb/data`。正式Compose默认不开放Browser；升级时须明确保留原图地址或迁移旧图卷，不能把新空图当作原图。

```bash
news2douyin-server --host 0.0.0.0 --port 18080 --db-url sqlite:///runs_v7/news2douyin_v7.db --storage-root runs_v7
```

打开 `/knowledge` 检查抽取与图分析状态。FalkorDB 未连接时可以查看原文和已有成果，图排序与关联会明确显示未就绪。未启用模型抽取时只有有限规则覆盖。

配置向量服务后，已整理事件会在后台生成向量。可在 `/knowledge` 的「事件向量」区按日期补算历史事件并试查相似结果。[事件向量配置与使用](docs/EMBEDDINGS.md)

在焦点图谱中打开「事件溯源」。给出根事件和日期即可由程序逐层构建搜索树。程序用 DuckDB 查询已下载的历史归档，缺档可以在原节点提交下载任务。搜索结束后可将已保存的树和原文证据交给 RunDesk 解读。[查找前因、历史补查与接口说明](docs/CAUSAL-SEARCH.md)

`/setup` 和 `/intake` 显示实际事务库类型及驱动，区分PostgreSQL正式模式和SQLite兼容模式。接收与投影后台错误独立显示；事务库不可读时，计数显示未知，仍可看到内存中保留的后台错误。

浏览器视图组件已随安装包本地提供，运行时无需第三方 CDN。国家图只绘制有明确国家角色依据的已报道行动；没有双边依据的材料仍留在列表。虚构示意图需要手动开启，不进入实际数据。

FalkorDB Browser 可在“运行管理 → 图数据库浏览器”配置网页入口。独立图Compose增加本机 `13000:3000` 端口；远程访问与认证地址配置见 [雷达视图设计与参考文献](docs/RADAR-VIEWS.md)。

深度研究和自动补查通过 `/research/settings` 连接 RunDesk/Codex，外部检索沿用 Exa 搜索票据和预算。图数据库、文本抽取模型和研究代理分别配置。

## 跑通核心流程

先在全量采集接收中心查看GDELT六流的接收、投影和抽取状态。需要定向检索、NewsNow采集或验证单批样本时，再使用采集策略页；原有WorldNewsAPI、DOC和计划保持可用。GDELT媒体来源国、地点提及与事件行动地分别处理。

从雷达或焦点“形成选题”，进入同一内容任务。选题阶段确定角度与原文，随后选择已有材料写稿、轻量补材或深度研究。研究结束后选择报告版本生成带引用的可编辑判断初稿，再整理脚本、审核、制作与导出。任务的作品阶段集中保存报告、制作包和视频；焦点继续跟踪。

[雷达频道、国家关系与文献依据](docs/RADAR-VIEWS.md) · [完整机制、算法边界、旧页面处理与恢复](docs/CORE-WORKFLOW.md) · [图结构契约](src/news2douyin/extraction/graph-schema.yaml) · [历史抽取与综述研究](docs/EVENT-EXTRACTION-SURVEY.md) · [RunDesk 配置](docs/DOCKER-RESEARCH.md)

## 验证

```bash
python -m pip install '.[dev,research]'
pytest -q
```

`tests/test_content_foundation.py` 使用真实 FalkorDB 验证关联、更正、专题排除和图重建；未安装验证用 falkordblite 时，该项明确跳过。`tools/check_workbench_live.py` 可启动本地服务并运行浏览器流程，需 Node、playwright-core 和可用 Chromium；设置 `NEWS2DOUYIN_TEST_POSTGRES_URL` 可对独立测试库验证PG路径。研究文本为测试夹具，不能替代部署后的真实模型、RunDesk 和搜索验证。[0.24验证记录](docs/validation/0.24.0/README.md)包含实际测试与分阶段合成基准；[0.23 记录](docs/validation/0.23.0/README.md)仅代表上一版本。

本轮交互验证可运行 `python tools/check_radar_live.py /tmp/n2d-radar-check`，另需 Node、playwright-core 和 `N2D_QA_CHROMIUM` 指向可用Chromium。测试新闻及抽取均为明确标记的虚构夹具。

## 网络与外部触角

DOC与完整GKG流共同读取 `NEWS2DOUYIN_GDELT_CONNECT_TIMEOUT=30`、`NEWS2DOUYIN_GDELT_READ_TIMEOUT=90`（秒），保留现场超时修复。GKG遇429遵守Retry-After并保留断点。

其他应用可调用 `POST /api/intake/documents`，使用 `Authorization: Bearer <NEWS2DOUYIN_INTAKE_TOKEN>`。未配置令牌时该入口不可用。标准文档封套保留来源编号、观察时间、发布时间、内容及元数据；新正文形成新版本。官方渠道名保留，第三方应用应使用自己的provider编号。这个入口不会隐式抓取远程网页。

GKG 投影优先处理过去七天内的已归档批次，旧批次仍会获得处理轮次。焦点图重建时，若报道在 PostgreSQL 缺少 GKG 人物或机构证据，会在后台按原始 URL 核对 DuckDB 原档。归档核对以所选报道的观测批次为参考，最多七个 UTC 日，找不到匹配时保留已知报道和事件。点击「重建焦点图」即可刷新，已有投影断点沿用。

离线测试或只查看旧数据可设置 `NEWS2DOUYIN_GKG_STREAM_ENABLED=0`；独立暂停文章投影可设置 `NEWS2DOUYIN_GKG_PROJECTION_ENABLED=0`。生产默认两者为1。

## 部署与容量

事务库、原始ZIP、DuckDB、作品和图卷都属于持久数据。备份与迁移须停应用写入并保留同一时点的数据；仅复制PostgreSQL不能恢复原档和作品。暂停采集不停止全部后台写入。空间与积压需按实际流量观察，大小保护超限时整批报错，不截断冒充完整接收。

正式Compose与Dockerfile已提供；现场27GB库未在本轮修改、迁移或自动清理。离线基准的规模、数据分布与运行环境须与现场区分，实测结果以当前版本验证记录为准。真实迁移前需要容量、备份与恢复演练。PostgreSQL运维、迁移的 `--source-stopped` 确认、断点续传及回滚说明见[操作手册](docs/POSTGRES-OPERATIONS.md)。

新增接收链路验证：`python tools/check_intake_live.py /tmp/n2d-intake-qa`，依赖真实DuckDB/FalkorDB与浏览器；上游批次用受控夹具，不宣称已完成公网全量镜像。
