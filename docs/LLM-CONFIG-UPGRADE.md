# News2Douyin 0.70.0 模型配置升级说明

原有部署可保留当前 `.env` 直接启动。升级后在「运行管理 → 首次运行检查 → 语言模型」核对实际使用的模型。每项都能显示连接来源以及服务端是否列出该模型。

## 四项用途

每套连接使用同一前缀下的 `BASE_URL`、`MODEL` 和 `API_KEY`。前两个字段必填，服务无鉴权时密钥留空。

| 页面名称 | 新变量前缀 | 用途 | 整组留空时 |
|---|---|---|---|
| 通用模型 | `NEWS2DOUYIN_LLM_DEFAULT_` | 新闻筛选、事件抽取、译读、普通初稿与摘要 | 读取旧 `OPENAI_BASE_URL`、`MODEL`、`OPENAI_API_KEY`，缺失项使用内置本地默认值 |
| 事件归因模型 | `NEWS2DOUYIN_LLM_EVENT_ATTRIBUTION_` | 提出待核前因，筛选和排序归因证据 | 读取旧 `NEWS2DOUYIN_ATTRIBUTION_*` |
| 焦点建图模型 | `NEWS2DOUYIN_LLM_FOCUS_GRAPH_` | 从事件或描述生成过滤图，用文字修改过滤图草稿 | 沿用事件归因模型的整套连接 |
| 焦点精筛模型 | `NEWS2DOUYIN_LLM_FOCUS_FILTER_` | 给经过召回和归组的焦点候选判断相关性 | 沿用通用模型的整套连接 |

焦点明确命中的直收规则仍直接在本地执行。建议为焦点建图选择更强的模型，为精筛选择小模型。向量检索使用原有的 Embedding 服务。RunDesk 的研究代理由「研究助手设置」管理。

配置组一旦填写了任意非空字段，系统便按该组解析，地址或模型名缺失会显示「配置需修正」。新组的密钥从本组读取，留空即无鉴权。只有整组空白时才继承另一套地址、模型和凭据。

## 旧变量到新变量

| 旧变量 | 对应新变量 |
|---|---|
| `OPENAI_BASE_URL` | `NEWS2DOUYIN_LLM_DEFAULT_BASE_URL` |
| `MODEL` | `NEWS2DOUYIN_LLM_DEFAULT_MODEL` |
| `OPENAI_API_KEY` | `NEWS2DOUYIN_LLM_DEFAULT_API_KEY` |
| `NEWS2DOUYIN_ATTRIBUTION_BASE_URL` | `NEWS2DOUYIN_LLM_EVENT_ATTRIBUTION_BASE_URL` |
| `NEWS2DOUYIN_ATTRIBUTION_MODEL` | `NEWS2DOUYIN_LLM_EVENT_ATTRIBUTION_MODEL` |
| `NEWS2DOUYIN_ATTRIBUTION_API_KEY` | `NEWS2DOUYIN_LLM_EVENT_ATTRIBUTION_API_KEY` |
| `NEWS2DOUYIN_ATTRIBUTION_CONTEXT_TOKENS` | `NEWS2DOUYIN_LLM_EVENT_ATTRIBUTION_CONTEXT_TOKENS` |

上下文窗口单独配置，用于归因证据分批。优先读取非空的新变量，其次读取旧变量，缺省为 `32768`。

## 升级步骤

1. 备份当前服务正在读取的 `.env`。若由容器、服务管理器注入变量，也备份相应配置。
2. 安装新版本并以原配置启动。在 `/setup#model-card` 核对四项用途。如果之前配置了两套模型，通常能看到「焦点建图 → 事件归因」「焦点精筛 → 通用模型」。
3. 想逐步改名时，把表中旧变量的值复制到新变量。一次复制完整的地址、模型和密钥。想让两个焦点模型独立时，可以只填写对应的两组；通用、归因配置可以继续沿用旧变量。
4. 重启服务。分别点击各用途的检查按钮，再用一个焦点生成过滤图草稿、用一组向量候选验证精筛。连接检查核对 `/models` 中的模型名称，生成能力由实际任务验证。

例如，只为两个焦点用途单独配模型时，增加以下设置即可：

```dotenv
NEWS2DOUYIN_LLM_FOCUS_GRAPH_BASE_URL=http://large-model.example:8000/v1
NEWS2DOUYIN_LLM_FOCUS_GRAPH_MODEL=large-model-id
NEWS2DOUYIN_LLM_FOCUS_GRAPH_API_KEY=

NEWS2DOUYIN_LLM_FOCUS_FILTER_BASE_URL=http://small-model.example:8000/v1
NEWS2DOUYIN_LLM_FOCUS_FILTER_MODEL=small-model-id
NEWS2DOUYIN_LLM_FOCUS_FILTER_API_KEY=
```

升级期间可以同时保留旧变量和新变量。需要回到原连接时，清空相应新组并重启，服务会重新读取旧配置或继承的配置。若旧变量还用于独立脚本，继续保留它们。旧素材脚本的 `--llm openai` 模式直接连接 OpenAI，继续读取显式提供给该工具的 `OPENAI_API_KEY`。

这次升级可继续使用原数据库和数据目录。
