# 写作智能体 V3.2

面向长文本生成与审改的多智能体事务型 Runtime，配套 Vue 3 + SSE 实时工作台。

**技术栈** · Python 3.12 · FastAPI · LangGraph StateGraph / Send · LangChain Core · Pydantic · 双 SQLite · Vue 3 · TypeScript · Vite · Docker Compose · GitHub Actions

## 系统架构

```mermaid
flowchart LR
    UI["Vue 3 + TypeScript<br/>章节编辑 · 仲裁面板 · SSE 监控 · Trace 瀑布图"]
    API["FastAPI /api/v2<br/>作品与任务 · /events · /trace"]
    Work["独立 Worker"]
    Flow["LangGraph 主状态机<br/>规划 · 写作 · 提取 · 审稿 · 修订"]
    Send["V3.2 Send 并行委员会<br/>连续性 · 节奏文风 · 合规"]
    Judge["确定性主编仲裁<br/>核对引文 · 按类别合并 · 隔离动作冲突"]
    Adapter["V2GatewayChatModel<br/>LangChain Core 契约适配"]
    Chat["Gateway<br/>契约校验 · 请求幂等 · 预算预留与结算"]
    Tool["只读 @tool<br/>故事图 · 历史章节混合检索 · 原文取证"]
    DB[("业务 SQLite · data.sqlite3<br/>事务 · 请求账本 · 预算 · 故事图 · Trace Span")]
    CP[("检查点 SQLite · checkpoints.sqlite3")]
    Model["OpenAI-compatible 模型"]

    UI -->|提交任务与作者决策| API
    API -->|SSE 与 Trace| UI
    API --> DB
    DB -->|领取待执行任务| Work
    Work --> Flow
    Flow <-->|interrupt / resume| CP
    Flow -->|committee 模式| Send
    Flow -->|写作与单审稿| Chat
    Send --> Adapter
    Adapter --> Chat
    Send --> Tool
    Send --> Judge
    Judge -->|结构化意见| Flow
    Chat --> DB
    Chat --> Model
    Tool -->|读取版本与证据| DB
```

## 核心工程设计

1. **事务型 Runtime 与模型网关。** 阶段提交与业务状态在 SQLite 事务内更新，LangGraph 检查点承接大纲确认和恢复。委员会经 `V2GatewayChatModel` 接入统一 Gateway，由网关按请求指纹复用响应，在发送前预留预算，返回后按已报告用量结算。并行 Critic 写入复用 Store 的写锁及 SQLite WAL / `BEGIN IMMEDIATE`。见 [Engine](agent_runtime/v2/engine.py)、[Gateway](agent_runtime/v2/gateway.py)、[适配层](agent_runtime/v2/langchain_adapter.py)。
2. **带原文证据的状态图与编辑影响闭包。** 人物、物品和关系投影保留章段来源，并区分当前事实、角色说法和回忆。作者改章后，`edit_impact` 沿已知依赖传播影响，对缺少依赖边的下游章节保留待复核状态。见 [故事图](agent_runtime/v2/story_graph.py)、[编辑影响分析](agent_runtime/v2/edit_impact.py)。
3. **审改防劣化与停机。** 补丁匹配当前原文，提交前检查新增复读、时序问题和事实证据。连续无可核验改善或审稿依据未变时停止自动处理，保存候选及未解决意见，交作者决定。见 [补丁安全门禁](agent_runtime/v2/revision_safety.py)、[停机策略](agent_runtime/v2/review_stopping.py)。
4. **三路审稿与确定性仲裁。** `Send` 并行派发角色专属 Skill。连续性官通过只读工具核查正文，调用数有硬上限。Fan-in 校验引文锚点，按缺陷大类聚簇，按优先级裁决互斥动作，低严重度意见进入 `advisory_notes`。见 [委员会](agent_runtime/v2/review_committee.py)、[只读工具](agent_runtime/v2/review_tools.py)。
5. **Vue 实时可观测性。** SSE 用事件 ID 续传角色进度、工具调用、仲裁和预算变化。Trace 接口按 Span 输出角色用量和并行重叠时间，前端渲染瀑布图。审稿意见可以定位对应版本的原文，候选可对照并由作者采纳。见 [Trace](agent_runtime/v2/trace.py)、[Vue 工作台](frontend/)。

## 历史章节混合检索

逐章起草从当前场景和人物线索生成查询，向写作上下文加入最多五段已写正文，同时保留故事状态。并行审稿的连续性角色可以调用 search_historical_chapters，再按章段复核原文。工具记录查询、命中切片和耗时。原文引证仍由既有仲裁核验。

章节按段落聚合切片，单块至多 500 字，边界允许重叠。SQLite 按作品、章号及内容指纹缓存切片和向量。检索只读取当前任务绑定版本的前文章节，修改后的章节重新索引，未变化的章节复用缓存。jieba + BM25 与 BGE 各召回十条，经 RRF 融合后去除高度重叠的片段。

- 本地 BGE：安装 fastembed==0.9.1，设置 AGENT_CHAPTER_BGE_LOCAL=1。首次使用会下载 BAAI/bge-small-zh-v1.5，后续在本机推理。
- 远程 BGE：复用 EMBEDDING_MODEL、EMBEDDING_DIMENSIONS 和 EMBEDDING_BATCH_SIZE。模型和嵌入服务分开时，另设 AGENT_CHAPTER_EMBEDDING_BASE_URL、AGENT_CHAPTER_EMBEDDING_API_KEY。
- 向量不可用时保留 BM25。设置 AGENT_CHAPTER_RAG_ENABLED=0 可复跑升级前的流程。

### 评测

本地 BGE 在 24 章合成稿上验证了 12 条精确实体查询和 12 条情节改写查询。命中要求返回片段包含标注的原文。

| 方案 | 前五条命中数 | MRR@5 |
| --- | ---: | ---: |
| BM25 | 17/24 | 0.6806 |
| BGE | 18/24 | 0.7500 |
| BM25 + BGE + RRF | 21/24 | 0.7618 |

[逐条结果](evaluation/chapter_rag_retrieval_results.json)同时记录预热后耗时。该实验衡量检索命中，审稿质量沿用独立对照。下列命令分别复跑检索评测和四个审稿样例的工具、引证流程。审稿 dry-run 使用确定性的模型替身。

~~~bash
python -m evaluation.chapter_rag_benchmark --out chapter_rag_retrieval.json
python -m evaluation.chapter_rag_review_benchmark --dry-run --out chapter_rag_review.json
~~~


同模型在线对照中，原工具组完成 4 个样例，混合检索组完成 1 个样例。混合检索成功通过搜索工具找回第 1 章的封签归属原文并核实冲突，其余 3 个样例因模型连接失败未完成。该次运行无法比较两组的整体审稿召回、误报或 Token 用量。[在线对照逐例状态](evaluation/chapter_rag_review_live_results.json)

## Eval 驱动演进

### 三轮中文审稿 A/B

每轮尝试同一组 **36 个变体**，覆盖一致性 16 个、审改可靠性 12 个和留出集 8 个。两臂使用 `gpt-6.2-sol`、推理档位 `low`、独立临时 SQLite，三轮均完成且无预算停止。每轮重新实跑 V2 Single，因此按轮次列出两臂。

| 轮次 / 两臂均有效变体 | 审稿臂 | 有效响应 | 缺陷召回 | 正常稿误报 | 原始锚点有效 | Mean / P50 / P95（秒） | 输入 / 输出 Token | 用量估算（¥） |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| V3.0 / 36 | V2 Single | 100.0% | 94.4% | 22.2% | 100.0% | 14.018 / 14.476 / 24.876 | 385,955 / 26,137 | 6.922976 |
| V3.0 / 36 | Committee | 100.0% | 77.8% | 33.3% | 96.1% | 21.190 / 21.422 / 27.908 | 429,525 / 57,959 | 9.638888 |
| V3.1 / 35 | V2 Single | 97.2% | 100.0% | 17.6% | 100.0% | 16.001 / 16.555 / 26.659 | 377,438 / 24,819 | 6.720542 |
| V3.1 / 35 | Committee | 100.0% | 77.8% | 11.1% | 83.5% | 21.534 / 22.378 / 28.067 | 390,399 / 42,316 | 8.066519 |
| V3.2 / 36 | V2 Single | 100.0% | 88.9% | 16.7% | 100.0% | 17.616 / 17.609 / 31.040 | 394,483 / 25,557 | 6.998391 |
| V3.2 / 36 | Committee | 100.0% | 94.4% | 27.8% | 100.0% | 18.162 / 17.691 / 25.474 | 352,302 / 36,642 | 7.175861 |

召回率和误报率分别使用有效问题稿和有效正常稿作分母。缺陷命中同时要求类别匹配和章段证据重叠。费用按返回用量估算，表中金额未计入预留。V3.1 的 V2 臂另有 ¥0.754755 未结算预留。评测涵盖只读审稿与视角补核，整稿采纳和实际改稿未评分。[评分实现](evaluation/v3_committee_benchmark.py)

- **V3.0** · 初版同锚点聚簇跨类别竞争。配对报告记录 3 条 V2 检出而委员会漏检的因果问题，以及 3 条新增误报。合规官输入 89,764 Token，编辑官输出 22,213 Token。来源 `evaluation/v3_runs/20261202_053644_909866Z/comparison_report.md`。
- **V3.1** · 按缺陷类别隔离聚簇，低严重度分流，合规规则缩编。委员会正常稿误报率降至 11.1%，合规官输入降至 39,425 Token。召回率仍为 77.8%，正文锚点被过滤 16 条，报告记录 2 条因果和 2 条重复漏检。来源 `evaluation/v3_runs/20261202_063022_683039Z/comparison_report.md`。
- **V3.2** · 连续性官恢复语义级重复类别、校准硬冲突严重度。编辑官仅提交逐字连续引文和至多 3 条短意见。视角补核保留来源核验门槛，实跑记录 36 个首轮批次、5 次来源复核。委员会召回率 94.4%、锚点有效率 100.0%、P95 为 25.474 秒，同时正常稿误报率为 27.8%，高于本轮 V2 的 16.7%。来源 `evaluation/v3_runs/20261202_070824_120850Z/comparison_report.md`。

原始报告和同目录 `results.json` 是本地评测产物。各轮报告保留逐样本差异、分角色用量和仲裁统计。

### 多章 Tool Calling 在线实测

`20261202_105919_302538Z` 使用 `gpt-6.2-sol`。初始提示仅含待审章正文与人物名录。两例均执行工具，共 **3 次调用**，计入估算预算 **¥0.174374 / ¥5.00**。

| 案例 | 工具调用 | 报告结论 |
| --- | --- | --- |
| `seal_custody`，4 章 | 2 次，`query_story_graph`、`get_chapter_excerpt` | 待核实。故事图检索无状态记录，摘录取了第 3 章，未取到第 1 章归属证据 |
| `watch_location`，5 章 | 1 次，`query_story_graph` | 脚本判为已核实。模型取到第 2 章值守证据，并明确位置冲突以两章发生在同一天为前提 |

来源 `evaluation/v3_tool_runs/20261202_105919_302538Z/tool_trace_report.md`。

## 仓库导航

| 路径 | 内容 |
| --- | --- |
| [`agent_runtime/v2/`](agent_runtime/v2/) | 状态机、网关预算、故事状态图、审稿委员会和 Trace API |
| [`frontend/`](frontend/) | 章节工作区、SSE 游标与瀑布图 |
| [`evaluation/`](evaluation/) | A/B、历史证据工具调用 demo 与评测输入 |
| [`tests/`](tests/) | 离线运行、并行审稿、预算、SSE 和托管回退回归 |

根目录的 V1 遗留文件保留作历史迁移和向后兼容归档。

## 快速启动

### Docker 单服务

使用 Docker Compose 2.24 或以上。在仓库根目录启动，同时运行 FastAPI 和独立 Worker。SQLite 账本及检查点、投稿包分别持久化到命名卷。[Compose 可选环境文件说明](https://docs.docker.com/compose/how-tos/environment-variables/set-environment-variables/#additional-information)

```sh
docker compose up --build
```

访问 [新版工作台](http://127.0.0.1:8000/)、[经典工作台](http://127.0.0.1:8000/legacy/) 或 [健康检查](http://127.0.0.1:8000/api/v2/health)。

镜像默认离线，根目录 `.env` 可缺省。需要真实模型时，按 [环境模板](agent_runtime/.env.example) 设置根目录 `.env`，填入 OpenAI-compatible 供应商配置与密钥，并显式设置 `AGENT_OFFLINE=false`。

### 本地前后端联调

使用 Python 3.12 和 Node 20.19+。在 Python 虚拟环境安装锁定依赖，从仓库根目录分别启动 API 与 Worker。

```sh
python -m pip install -r requirements-agent-verified.txt
python -m uvicorn agent_runtime.v2.api:app --host 127.0.0.1 --port 8000
```

```sh
python -m agent_runtime.v2.worker
```

```sh
cd frontend
npm ci
npm run dev
```

访问 [Vite 开发工作台](http://127.0.0.1:5173/)。`npm run build` 生成 `frontend/dist` 后重启 API，根路径自动托管 Vue。构建产物缺失时根路径回退到经典工作台。

### 离线验证

在仓库根目录运行后端检查。测试与两个 dry-run 均使用离线数据。在 Linux 上，全量测试还需要 `pwsh` 执行旧版投稿包脚本回归。

```sh
python -m pytest tests -q
python -m evaluation.v3_committee_benchmark --suite all --dry-run
python -m evaluation.v3_tool_calling_demo --dry-run
```

```sh
cd frontend
npm ci
npx vue-tsc --noEmit
npm run build
```

GitHub Actions 在 `main`、`master`、`feat/**` 上执行这两组检查。见 [CI 工作流](.github/workflows/ci.yml)。
