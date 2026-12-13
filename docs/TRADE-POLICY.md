# 中美贸易政策监测 · News2Douyin 0.89.0

## 连接 TradeView 5.35.0

在原服务环境设置 `NEWS2DOUYIN_TRADE_VIEW_PUBLIC_URL`，填写浏览器可访问的 TradeView 根地址，可以包含反向代理前缀。请勿填写关税页面路径、访问密钥或其他查询参数。重启后在「事件雷达 → 世界态势 → 贸易政策」点「关税历史」。未设置时页面给出配置提示，监测本身不受影响。

「核对归档」中仅对审核通过的六位编码显示「查关税历史」。链接只携带商品编码，进口方、伙伴、税率类型和年份由使用者选择。HS2、HS4、国内八位及十位税号不自动转换。WITS 数据与 WTO–IMF 导入批次均在 TradeView 内保存。此版本不改变 News2Douyin 的原有监测计划或数据库结构。

## 升级和第一次检查

先按原部署方式备份数据库、运行目录和配置，再停止旧服务。解压后，在应用原来的 Python 虚拟环境里执行以下命令。

```bash
python -m pip install --upgrade "./release-0.89.0/news2douyin-0.89.0-py3-none-any.whl[research]"
```

沿用原启动命令、数据库和运行目录。使用 Docker 的环境沿用原卷，按主说明重新构建镜像。服务启动时自动建表。原来已启用的可选组件可以保留，PDF 附件提取需要 research 依赖。

1. 打开「事件雷达 → 世界态势 → 贸易政策」，也可直接访问 `/radar/trade-policy`。
2. 点「检查全部来源」，或在来源卡片上单独检查。任务进入后台，刷新查看结果。目录数字表示本次发现的条目数，正文和附件另有待处理和失败计数。重复点击会合并尚未完成的同一检查。
3. 首次 CSL 检查只保存基线，没有变动提醒。首次成功扫描的公告目录标为「首次目录」。勾选「排除首次目录」可隐藏这些记录。单独提交原文地址产生的收录记录也可能是旧公告。
4. 在「监测计划」中分别设置自动或手动。建议 CSL 每 1440 分钟检查一次，公告目录先用 360 分钟。选择「继承环境设置」时，沿用 `NEWS2DOUYIN_POLICY_SOURCES_AUTO`，默认关闭。旧部署如已设置为 1，新来源也会每 1440 分钟自动检查。若希望只启用个别来源，先将总开关设为 0，再逐个开启。
5. 按商品、机构或文号筛选，打开「核对归档」检查公告和附件。可从归档页建立研究事项，再沿用原有商品证据和贸易数据需求流程。关键词覆盖标题、文号、摘要和已保留的变动信息。收录起止日期按北京时间计算，包含首尾两天。公告的日期和生效时间请核对原件，尤其要留意延期、分批实施及例外条款。

## 数据范围

| 来源 | 入口与处理 |
| --- | --- |
| 商务部 | [政策发布](https://www.mofcom.gov.cn/zcfb/index.html)，识别正式公告、部令和通知 |
| 海关总署 | [中国电子口岸](https://www.chinaport.gov.cn/policy/document/index.html) 的官方转载，核对来源和返回编号 |
| 财政部关税司 | [政策文件](https://gss.mof.gov.cn/gzdt/zhengcefabu/)，包括税委会公告和相关关税文件 |
| 美国 BIS | [联邦公报目录](https://www.federalregister.gov/api/v1/documents.json?conditions%5Bagencies%5D%5B%5D=industry-and-security-bureau&order=newest&per_page=20) 按机构取最近记录，按日期和文号核对 [GovInfo](https://www.govinfo.gov/) 正文，包含通知及拟议规则 |
| 美国 CSL | [美国国际贸易管理局的综合筛查清单](https://www.trade.gov/consolidated-screening-list)，读取官方 CSV 并比较分表。覆盖多部门名单，每条记录保留原分表名称 |

每个公告来源每次最多检查首屏的 18 个匹配入口。新地址立即排队，已见正文默认间隔一天再抓取。遇到发布高峰、访问中断或站点版式调整时可能漏收，可在「公告原文与附件」补交允许的公告地址。美国原文接受 GovInfo 的 FR 公报 HTML 地址。历史归档在原页面继续可用，旧公告在复查时补入监测列表，不会整库重放。公告版本与新收录记录分开，生效日无法直接识别时保留空值。主题由关键词初筛，条目仍需人工复核。

首次目录的公告及其随附资料在订阅中标为历史，默认实时规则跳过。后续公告沿用 `policy_notice` 与 `policy_attachment`。CSL 只在差异成立时产生 `screening_change`，渠道为 `csl`。可通过「运行管理 → 订阅与分发」设定规则。默认外贸研究不会因每一条名单变化自动启动。名单条目的出现、消失或更名可能来自数据维护，不能仅凭记录变化判断法律效果。清单按主体核查，系统不会把主体变化直接映射到 HS 编码。

## 数据完整性和排错

- 新增 `PolicySnapshot`、`PolicySignal`、`PolicyInitialNotice` 三张表，由原数据库启动流程创建。CSL 以分表 source 和记录 _id 联合识别，忽略行序、冗余空白和来源链接变化。相同内容不新增快照。每个有效版本保留官方 CSV，按 SHA-256 校验。下载时可在表格工具中按纯文本导入，勿直接执行外部内容。
- 清单数据量过小、标识重复、缺表、结构异常或单次差异超过旧版数量的 8%（至少 50 条）时保留旧版并显示错误。首版至少需要 10,000 行、8 张分表及 Entity List。这些是程序采用的异常保护阈值。若官方确实调整结构或大规模更新，需复核并调整采集规则。不要清空旧档案。
- 失败任务由原队列退避重试，达到上限后可按来源手动重试。检查目录成功后，正文或附件仍可能单独失败。持久化和备份要同时覆盖数据库和原运行目录下的 `policy-sources/objects`。清单含个人信息，应限制服务和存储访问，不把整份清单直接对外发布。
- 五个来源都不需要 GTA 密钥。默认公告走现有公网直连校验。若部署环境只允许通过代理访问官方站点，可配置可信的 `HTTPS_PROXY` 并设置 `NEWS2DOUYIN_POLICY_USE_ENV_PROXY=1` 后重启。此选项仅作用于政策来源，逐跳检查官方域名。CSL 的固定官方下载使用 Requests 的网络配置，允许最大 40 MiB。公告和附件仍限制为 4 MiB。SOCKS 代理需要安装 `requests[socks]`。

## 查询接口

- `GET /api/v1/trade-policy/status` 返回来源最近检查、定时设置、队列状态和最近的有效 CSL 版本。最近变动时间与最近检查时间分开。
- `GET /api/v1/trade-policy/events` 每页 30 条。支持 source、action、topic、q、start、end、changes、page。日期格式为 YYYY-MM-DD。changes=1 排除首次目录。记录中的 evidence、previous 为本地证据地址，url 为外部来源。
- source 可选 mofcom、gacc、tariff_cn、bis、csl。action 可选 initial、notice、revision、added、removed、changed。topic 可选 tariff、control、remedy、access、screening、other。
- `GET /radar/trade-policy/snapshots/{revision}` 下载指定 CSL 原件。失败或校验不符时优先检查归档卷。

本地监测覆盖上述五路内容。WTO–IMF 和 WITS 由 TradeView 管理。欧盟及英国监测尚未接入，尚未计算商品贸易敞口或推断政策影响。
