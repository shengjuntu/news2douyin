# 研究贸易读接口 V1

此接口自 News2Douyin 0.78.0 与 TradeView 5.22.0 起提供。两套应用独立升级，现有读接口、周报入口及已冻结报告仍可使用。

## 读取能力

1. 先读取既有的 `GET /api/v1/comtrade/reporters`。成功响应带有 `X-Trade-Research-Contract: 1` 时，调用 V1。成功响应无该标头时使用旧查询，记录旧接口可提供的证据。连接、鉴权或数据错误应在业务端报告。
2. `GET /api/v1/research-trade/capabilities` 返回双方协商所用的版本及各来源能力。当前的 `un_comtrade` 提供 `trade_value` 和 `import_share`。其中 `trade_value` 使用当前已有的中国报告方（156）月度金额与数量。外置 Comtrade 模式没有新版接口所需的本地台账与分片核验能力。
3. `GET /api/v1/research-trade/monthly` 查询一个来源、一个月和一个精确口径。参数为 `source`、`metric`、`reporter_code`、`partner_code`、`flow_code`、`classification_code`、`cmd_code`、`period`。商品编码为有效层级的 2/4/6 位字符串。月份为 YYYYMM。流向 `M` 表示进口，`X` 表示出口。份额由同一报告方的伙伴进口额与其自全球进口的总额计算。

这些路由返回 JSON 对象，按 `X-API-Key` 使用 TradeView 的读取权限。已有只读互通密钥可沿用。生产环境中，若启用 TradeView 密钥校验，可使用受只读路由限制的 `TRADE_VIEW_MCP_API_KEY`。

## 观测的口径与证据

| 字段 | 含义 |
| --- | --- |
| `contract_version`、`query` | 版本号与规范化后的完整查询。报告方和伙伴是不同角色，编码在来源内有意义。 |
| `coverage.publication` | 本地目录有可核发布记录时为 `published`，其余为 `unknown`。 |
| `coverage.local` | 对精确查询所需分片的本地可用性。可能为 `verified`、`partial`、`missing` 或 `unknown`，原因见 `reason`。 |
| `coverage.record` | 完整或可验证的范围内，可按精确条件核对为 `present` 或 `absent`；无法确认则为 `unknown`。 |
| `value`、`unit` | 金额为美元，份额单位为百分比。无法给出可信数值时返回 JSON `null`。真实记录为 0 时保留 0。 |
| `quantity` | 可验证时包含数值与原始计量单位；无法确认时为空。 |
| `components` | 可验证的同口径进口份额分子与分母，单位为美元。 |
| `evidence` | 统计提供方、可用的原分片标识与内容指纹、发布记录时间和修订标识。上游无凭据的字段保持未知。 |

月度查询返回当前可核观测。历史封版由消费端保存当时采用的观测版本和值，并使用报告截止时间筛选当时已经取得的记录。已归档的旧报告按原格式读取。旧国家关系观测保留采集时保存的数据，不推断已丢失的统计地区或分片来源。

接口的机器可读定义位于 [RESEARCH-TRADE-V1.schema.json](RESEARCH-TRADE-V1.schema.json)。接口允许增加字段，版本变化由能力查询显式宣布。

## 地区映射

News2Douyin 按来源、角色与统计月份解析国家到 Comtrade 地区。官方报告方表和伙伴表分别归档其校验值及适用期。地区选择使用通用国家标识对应的来源惯例，例如现行美国普通观测采用 842、法国采用 251、印度采用 699。具有独立统计范围的代码通过原生查询显式传入。映射不明确或统计地区在月内发生切换时，需要明确统计区域再查。

- [UN Comtrade 报告方表](https://comtradeapi.un.org/files/v1/app/reference/Reporters.json)
- [UN Comtrade 伙伴地区表](https://comtradeapi.un.org/files/v1/app/reference/partnerAreas.json)
- [UN Comtrade 关于报告方及伙伴的说明](https://uncomtrade.org/docs/reporters-and-partners/)

地区参考表更新时，把两张官方 JSON 放在同一目录。使用 `python tools/build_comtrade_areas.py 参考目录 --version YYYY-MM-DD --output 待核JSON` 生成带来源校验值的新表，核对受影响地区和历史查询再发布。

## 独立升级

先升级 News2Douyin 时，读取旧 TradeView 的 Comtrade 接口。先升级 TradeView 时，既有接口仍服务旧周报。两边都升级后自动协商 V1。应用数据目录保持原有配置。升级前可保留原安装包和数据库快照；回到旧程序时，旧报告与旧查询仍按原路径读取。TradeView 5.23.0 与 News2Douyin 0.79.0 沿用此版本协商并增加中国海关原表来源。导入和查询条件见[中国海关月度原表导入](CUSTOMS-IMPORT.md)。
