# 写作智能体 V2｜AI 应用开发实习简历与面试证据包

审计日期为 2026-12-02。范围为 Gemini 交接包中的 `写作智能体V2`，以本包的源码、测试、fixture 和归档说明为证据。项目可以表述为**面向长文本生成与编辑的多阶段 Agent Runtime**，用小说场景验证阶段恢复、可追溯记忆、受控编辑和评测能力。交接包保留旧实现与历史说明供兼容性分析。[交接基线](GEMINI_先读.md) · [V2 架构](docs/v2-architecture.md)

## 1. 核心架构与评测指标台账

### 1.1 系统规模与行为回归

| 项目 | 核对结果 | 精确出处与口径 |
| --- | --- | --- |
| Runtime 规模 | `agent_runtime/` 共 **89 个 Python 文件、19,613 物理行**。其中 `v2/` 有 **52 个文件、9,650 物理行**，已包含 `stages/` 的 **6 个文件、1,621 物理行**。阶段目录含 5 个实现模块及 `__init__.py`。 | 递归统计 [agent_runtime/](agent_runtime/) · [agent_runtime/v2/](agent_runtime/v2/) · [agent_runtime/v2/stages/](agent_runtime/v2/stages/)。对 `*.py` 逐文件计行，含空行和注释，排除字节码、前端、测试及工具。 |
| 测试规模 | **58 个测试文件、1,020 个收集用例**，含参数化展开。其中 **33 个 `test_v2_*.py` 文件、749 个用例**，按文件名前缀统计。 | 本次在临时副本运行 `python -m pytest tests --collect-only -q -p no:cacheprovider`。源码范围为 [tests/](tests/)，目录配置见 [pytest.ini](pytest.ini)。交接说明另记载本快照此前全量 **1,020 项通过**。[GEMINI_先读.md](GEMINI_先读.md#验证与边界) |
| 本次重点重跑 | **242 项通过**，包含恢复 25、人工编辑影响 36、离场守卫 64、重复与离场回归 52、停机 41、审改基准 19、修订契约集成 5。 | 本次在临时副本对表列七个文件运行 `pytest -q -p no:cacheprovider`。各项来源依次为 [test_v2_recovery.py](tests/test_v2_recovery.py)、[test_v2_edit_impact.py](tests/test_v2_edit_impact.py)、[test_v2_departure_guard.py](tests/test_v2_departure_guard.py)、[test_v2_quality_regression.py](tests/test_v2_quality_regression.py)、[test_v2_review_stopping.py](tests/test_v2_review_stopping.py)、[test_v2_review_repair_benchmark.py](tests/test_v2_review_repair_benchmark.py)、[test_v2_revision_contract_integration.py](tests/test_v2_revision_contract_integration.py)。 |
| 其他关键覆盖 | 任务控制 51、架构行为 27、效率与请求行为 28、候选批量编辑 42、相邻重复守卫 65、整稿验收 16。测试覆盖业务事务回滚、取消后的迟到响应、幂等重放、过期预览、检查复用、预算和费用状态等。 | 本次收集计数。[test_v2_controls.py](tests/test_v2_controls.py) · [test_v2_architecture.py](tests/test_v2_architecture.py) · [test_v2_efficiency.py](tests/test_v2_efficiency.py) · [test_v2_free_check_batch.py](tests/test_v2_free_check_batch.py) · [test_v2_repetition_guard.py](tests/test_v2_repetition_guard.py) · [test_v2_editorial_acceptance.py](tests/test_v2_editorial_acceptance.py)。测试全局阻断外网连接见 [tests/conftest.py](tests/conftest.py)。行覆盖率和分支覆盖率【仓库未记录】。 |
| 规则与评测入口 | **3 个领域 Skill**。当前 V2 编译器将模型任务映射到主创作、局部编辑或合规规则，并按预算选取段落。评测目录保留 **6 份 fixture**，下表分别列示，样本不可直接加总为独立盲测规模。 | [skills/](skills/) · [prompting.py](agent_runtime/v2/prompting.py#L6) · [evaluation/fixtures/](evaluation/fixtures/) |

### 1.2 评测集与实测结果

| 基准 | 样本与评测设计 | 核实到的结果 |
| --- | --- | --- |
| OpenMEVA 外部扰动 | **80 个英文短片段，40 对**，原版与扰动版各 40。时间、因果、一致性、语义重复各 10 对。固定上游版本，按来源 ID 与哈希挑选正常／扰动对。扰动标签沿用数据源定义。 | 有导入、批审、响应有效性和告警评分实现。真实模型检出率、误报率、有效响应数、耗时、Token【仓库未记录】。适用范围为英文短片段的扰动检出诊断。[openmeva_review.jsonl](evaluation/fixtures/openmeva_review.jsonl) · [benchmark_sources.py](agent_runtime/v2/benchmark_sources.py#L8) · [review_repair_evaluation.py](agent_runtime/v2/review_repair_evaluation.py#L119) |
| V1 审查可靠性 | **20 个合成片段，10 对**。开发 12 个（6 对），留出 8 个（4 对）。正常与矛盾版本按组划分，覆盖知情、亲属关系、交接、时间和主线兑现等。 | 历史文档记载原提示与压缩候选各跑 20 次，共 **40 次**。有效响应 **18/20 → 19/20**。同有用量的 18 个片段，压缩候选输入 Token **约减少 22.6%**，同时漏掉亲属矛盾与主线兑现问题，最终未采用。最终证据策略只做历史响应离线重放，新增调用 **0**。准确检出／误报明细、完整请求记录与最终配置的付费全量复测【仓库未记录】。此 Token 数字归属 V1 未上线的压缩方案。[review_reliability_v1.jsonl](evaluation/fixtures/review_reliability_v1.jsonl) · [agent_runtime/README.md](agent_runtime/README.md#审查可靠性评测) |
| V2 一致性小样本 | **16 个片段，8 对**。开发和留出各 8 个（各 4 对）。每轮可做一次批量模型审稿，评分按分割统计有效响应、告警、证据与修订许可。 | 有裁剪公开载荷、保留失败轮及本地评分实现。留出集真实检出、误报、证据命中、用量和时延【仓库未记录】。[v2_story_consistency.jsonl](evaluation/fixtures/v2_story_consistency.jsonl) · [editorial_evaluation.py](agent_runtime/v2/editorial_evaluation.py#L32) · [V2 架构](docs/v2-architecture.md#验收与采纳边界补齐2026-10-11) |
| V2 审改可靠性／修订留出集 | `v2_review_repair.json` 含 **6 对／12 个变体**，`v2_revision_holdout.json` 含 **4 对／8 个变体**。由 `chinese_cases()` 将每对展开为正常与问题稿，覆盖视角、因果、重复。评分区分模型报警、证据命中、自动修订许可、实际正文变化与修订契约。 | 本次重点测试覆盖无效响应、保留要求、复用已保存补丁、用留出 fixture 回放报告等。留出回放测试自行构造标记为 `live` 的报告用于验证程序，真实模型检出、误报、改稿成功率和调用成本【仓库未记录】。工具预期的 `evaluation/review_repair/latest.json` 在本包缺失。[v2_review_repair.json](evaluation/fixtures/v2_review_repair.json) · [v2_revision_holdout.json](evaluation/fixtures/v2_revision_holdout.json) · [review_repair_evaluation.py](agent_runtime/v2/review_repair_evaluation.py#L21) · [test_v2_revision_contract_integration.py](tests/test_v2_revision_contract_integration.py#L85) |
| V2 重复与离场离线回归 | **14 个匿名样例**，3 个明确缺陷、9 个正常对照、2 个交作者判断。私有标签和参考修订分离。 | 本次运行 `python -m agent_runtime.v2.quality_regression`，结果为 `offline_contract_gate=passed`、`current_mechanical_rule_gaps=[]`、模型调用 **0**。文档记载初版漏掉的 **2 个**固定离场案例现均检出。另有 **47 组**离场正常对照未误报，限该规则的测试分布。真实模型 precision、recall、误报率、修复率【仓库未记录】。[v2_repetition_departure.json](evaluation/fixtures/v2_repetition_departure.json) · [quality_regression.py](agent_runtime/v2/quality_regression.py#L113) · [quality-regression.md](docs/quality-regression.md) · [departure-order-check.md](docs/departure-order-check.md#保守排除) |
| V2 整链路在线验收 | `v2_live.py` 定义 **4 个内置题材**，接着执行 **1 个旧稿回归入口**。记录任务状态、已报告用量、章节长度及意见。脚本里的自动确认用于验收流程。 | `evaluation/v2_runs/<运行目录>/results.json` 与 `evaluation/v2_quality_acceptance/` 缺失，交付率、用量、延迟和实际成稿质量【仓库未记录】。旧稿阶段会从 `短篇/*/.agent/state.json` 取输入，本包缺该状态，完整脚本会在该取数点停止。报告脚本只有聚合逻辑。[v2_live.py](evaluation/v2_live.py#L22) · [旧稿回归入口](evaluation/v2_live.py#L88) · [v2_quality_report.py](evaluation/v2_quality_report.py) · [evaluation/README.md](evaluation/README.md) |

### 1.3 优化前后及用量口径

| 可追问的对照 | 证据与能支持的结论 |
| --- | --- |
| V1 一致性影响的在线预实验 | 历史说明记载 **20 次**请求，初始 **12 次**含 **4 次**抽取失败，后续 **8 次**基于显式预置纠正做受控返修与复检。**4 个场景**均只改第 2 节并保留第 1、3 节，**1 个**完成复检，**3 个**仍需作者复核。原 `evaluation/runs/events_live_20261002/report.html` 与 `evaluation/runs/events_confirmed_20261002/report.html`【仓库未记录】。适合讲清「抽取不稳定时怎样保护修改范围」。[agent_runtime/README.md](agent_runtime/README.md#事件状态与修改影响实验性) |
| V1 直接、分阶段和完整流程 | 早期文档记载 3 个开发题目中，直接生成 **3/3** 完成但均有编号或长度问题，分阶段 **3/3** 完成且 **2/3** 通过当时的机械代理指标。完整续跑累计约 **6.8–10.7 万 Token／任务**，分阶段约 **0.32–0.35 万**。有跨版本续跑，实际货币费用及人工盲评【仓库未记录】。另一次精简真实演示为 **6 次**请求、已报告 **6,284 Tokens**，其中改写超时的用量未知。引用时保留「早期预实验」「流程演示」限定。[三任务预实验](agent_runtime/README.md#真实三任务实验与修复2026-10-01) · [精简演示](agent_runtime/README.md#可复现演示与验证) |
| V1 质量门禁的实际问题稿 | 历史说明中的 **12 章**稿件第 5 章达 **6,070 字符**，数句重复 **11–12 次**，终稿确认返回 **409**，正文哈希保持一致，模型请求仍为 **24 次**。同文档记录当时 **240 项**回归通过。整稿候选后续版本说明记载 **257 项**通过，其中 **17 项**验证自动整稿修订。两者为不同历史快照的工程测试。[writing-quality-20261005.md](docs/writing-quality-20261005.md#实际稿件验证) · [automatic-revision-20261005.md](docs/automatic-revision-20261005.md#接口) |
| V2 局部编辑的调用范围 | **5 章**假响应测试里，对第 1 章的内容修改触发 **3 章**模型重提取、**2 章**本地索引刷新，随后 **1 次**主审仍看到全部 5 章。纯排版对照复用可核验的视角检查，断言只发送 **1 次**主审。可说明模型工作量按影响范围分配；真实 Token 节省和成本比例【仓库未记录】。[test_v2_edit_impact.py](tests/test_v2_edit_impact.py#L119) |
| V2 编译、缓存、停机与费用 | 同份正文的请求载荷只保留一份带编号副本，按正文前缀、作者约束、大纲、模型和规则哈希复用有效检查。停滞用例验证整轮无改善时不增加下一次主审或补救调用。调用前按 UTF-8 字节作保守估算，按供应商返回 usage 结算，未知状态保留预留。V2 同模型同样本的 Token、时延和实付费用对照【仓库未记录】。[efficiency.py](agent_runtime/v2/efficiency.py#L17) · [model_format.py](agent_runtime/v2/model_format.py#L24) · [budget.py](agent_runtime/v2/budget.py#L16) · [test_v2_review_stopping.py](tests/test_v2_review_stopping.py#L139) |

`evaluation/runs/` 在本包只有 [旧审稿提示对照源码](evaluation/runs/review_reliability_before_20261002/source/review_prompt.py)，因此历史 README 数字按原文摘要引用。在线框架输出的有效响应率、模型告警率、允许自动修订的比例、实际补丁契约通过率分属不同指标。面试引用时保留分母和失败样本口径。[评测目录说明](evaluation/README.md) · [审改指标计算](agent_runtime/v2/review_repair_evaluation.py#L119)

## 2. V1 → V2 架构升级与 4 大工程亮点

V1 已有服务端自动推进、分段存稿、文件锁、候选采纳和事件实验。V2 把这些能力迁到以作品和任务为中心的业务状态机，由独立 Worker 运行，采用场景级提交、SQLite 事务、独立的正文／记忆版本和可验证的采纳边界。主入口为 `/api/v2`，V2 app 对旧写入路由返回 410。V1 的 `.agent/automatic_revision/` 及旧阈值属于对应历史实现。[旧 Runtime](agent_runtime/README.md#状态与恢复) · [旧自动修订](docs/automatic-revision-20261005.md) · [V2 API](agent_runtime/v2/api.py#L572) · [V2 架构](docs/v2-architecture.md)

### 2.1 业务 Runtime 契约、预算与断点续跑

- **痛点**　长任务可能跨浏览器关闭、供应商超时和进程重启。响应已保存与正文已提交需要各自可判定。
- **代码级方案**　`BookService` 与 `JobService` 校验作品版本、创建幂等键与作者命令。`Engine` 按 SQLite 中的业务阶段选择 LangGraph 节点，每次执行一个节点，规划通过 `interrupt` 等待作者。写作把大纲编为场景与节拍，保留已生成前缀、场景哈希与游标，按已写和剩余篇幅计算本场预算。`Store.node_commit` 在同一事务提交操作结果、版本指针和任务进度。网关另存请求指纹、预留预算和响应，解析时区分纯正文结束标记与结构化输出契约。流式传输对总时长、首数据和控制指令分别设检查；取消后的迟到响应留档，旧任务续接携带历史成本与补救记录。[book_service.py](agent_runtime/v2/book_service.py#L62) · [job_service.py](agent_runtime/v2/job_service.py#L25) · [engine.py](agent_runtime/v2/engine.py#L13) · [planning.py](agent_runtime/v2/stages/planning.py#L36) · [writing.py](agent_runtime/v2/stages/writing.py#L244) · [control.py](agent_runtime/v2/control.py#L21) · [store.py](agent_runtime/v2/store.py#L227) · [gateway.py](agent_runtime/v2/gateway.py#L134) · [response_contracts.py](agent_runtime/v2/response_contracts.py#L6) · [request_stream.py](agent_runtime/v2/request_stream.py#L11) · [workflow_resume.py](agent_runtime/v2/workflow_resume.py#L11)
- **落地效果**　可以复用已保存响应及已提交结果，按阶段从中断处继续。未知请求阻断后续模型操作，显式重试另行记录，预算保持累计。两份 SQLite 库分别承载业务数据和图检查点，原子性覆盖业务提交。本机单 Worker 串行发起阶段内的模型请求，供应商执行和扣费可能仍待核对。[worker.py](agent_runtime/v2/worker.py#L19) · [test_v2_recovery.py](tests/test_v2_recovery.py) · [test_v2_efficiency.py](tests/test_v2_efficiency.py#L351)

### 2.2 长程状态图、证据记忆与编辑影响传播

- **痛点**　只靠最近上下文会丢失中段信息，历史事实还可能在前文修改后失效。回忆、人物口述和当前发生的事件有不同的可信状态。
- **代码级方案**　提取节点保存章段、引文、来源哈希、依赖章、事发范围与说法状态。当前状态视图由有效证据派生，按叙述位置投影持有、位置、关系、知情状态。同位置冲突保留候选值，回忆和计划保留历史语义。写作按人物、词面匹配、近期和作者确认状态选取记忆，并保留原文摘录及省略来源统计。正文和记忆分别存为不可变快照。编辑时以有效依赖边求传递闭包，明确影响安排重提取，未知后章安排本地索引并保留复查。[extraction.py](agent_runtime/v2/stages/extraction.py#L11) · [story.py](agent_runtime/v2/story.py#L110) · [story_graph.py](agent_runtime/v2/story_graph.py#L47) · [context.py](agent_runtime/v2/context.py#L16) · [continuity.py](agent_runtime/v2/continuity.py#L14) · [revision_repository.py](agent_runtime/v2/revision_repository.py) · [edit_impact.py](agent_runtime/v2/edit_impact.py#L29)
- **落地效果**　作者可查看有来源的状态，局部修改后按范围恢复记忆，有效历史可追溯。依赖覆盖是选择性抽取的，缺边留下未知，全文复核继续兜底。V1 的 `EventLedger` 与 BGE／FAISS 历史素材检索属于早期能力。V2 默认主链路使用应用层事实、关系投影和预算化原文上下文。[event_ledger.py](agent_runtime/event_ledger.py#L32) · [memory.py](agent_runtime/memory.py) · [edit_impact.py](agent_runtime/v2/edit_impact.py#L68) · [test_v2_edit_impact.py](tests/test_v2_edit_impact.py)

### 2.3 审改闭环、防劣化守卫与停止条件

- **痛点**　把模型自评直接转成改稿权限，容易重写正常回忆、越界改章节，或者在同一问题上重复付费。
- **代码级方案**　主审意见绑定当前章段，独立裁定结合原文、缺陷类型、证据与作者授权选择修订候选。局部 patch 需在当前版本可定位且范围不重叠，整章替换另查来源哈希。机械守卫比较修订前后，截住新引入的重复、明确时序回退及视角风险；因果修复还需核对未改动前提与修改后的依据。对同一问题按证据与文本哈希累计失败，连续 **2 次**无可验证改善时停掉该问题的自动尝试。整轮无改善、审稿依据未变均可独立停机。普通整稿修订最多 **2 轮**，符合条件才进入每章 **1 次**定向补救，另有显式的有界作者续接。[stages/review.py](agent_runtime/v2/stages/review.py#L90) · [workflow_review.py](agent_runtime/v2/workflow_review.py#L123) · [stages/revision.py](agent_runtime/v2/stages/revision.py#L250) · [revision_safety.py](agent_runtime/v2/revision_safety.py#L139) · [repetition.py](agent_runtime/v2/repetition.py) · [departure.py](agent_runtime/v2/departure.py) · [efficiency.py](agent_runtime/v2/efficiency.py#L101) · [review_stopping.py](agent_runtime/v2/review_stopping.py#L47) · [repair_policy.py](agent_runtime/v2/repair_policy.py#L101) · [V2 补救约定](docs/v2-architecture.md#失败章节补救与修订结果2026-10-11)
- **落地效果**　停机可保留完整候选和未完成事项，继续审改由作者发起。语义待核验与已通过验收分别显示。常规采纳需当前完整候选及有效验收，作者带意见采纳则记录原因，仍验证正文完整性与硬上限。[book_service.py](agent_runtime/v2/book_service.py#L392) · [test_v2_review_stopping.py](tests/test_v2_review_stopping.py) · [test_v2_editorial_acceptance.py](tests/test_v2_editorial_acceptance.py)

### 2.4 领域 Skill 编译与离线／在线 Eval

- **痛点**　把全部领域规则塞入同一提示会膨胀上下文，事后也难解释某个响应执行了哪一版规则。
- **代码级方案**　V1 的 `SkillRegistry` 有固定白名单及 front matter 校验。V2 的 `Gateway.snapshot` 固化技能、参考文档、规则和模型配置。每次由 `PromptCompiler` 按任务选主 Skill 与相关段落，保存路径、哈希、选入与省略信息。业务代码保留输出协议和写入权限。评测将 `judge_only` 与模型输入分离，离线用假响应验证行为和评分契约，在线在隔离库通过模型网关执行并记录失败、用量及聚合结果。[skills.py](agent_runtime/skills.py#L21) · [skills/README.md](skills/README.md) · [gateway.py](agent_runtime/v2/gateway.py#L28) · [prompting.py](agent_runtime/v2/prompting.py#L9) · [editorial_evaluation.py](agent_runtime/v2/editorial_evaluation.py) · [review_repair_evaluation.py](agent_runtime/v2/review_repair_evaluation.py) · [quality_regression.py](agent_runtime/v2/quality_regression.py)
- **落地效果**　能复查历史调用使用的模型与规则材料，规则变化时重算相关依据。领域插件当前通过固定映射扩展，增加全新任务仍需更新编译映射及输出契约。回归可检出协议与状态行为的退化。真实模型指标以具体在线产物为准。[WORKFLOW.md](WORKFLOW.md) · [efficiency.py](agent_runtime/v2/efficiency.py#L40) · [evaluation/README.md](evaluation/README.md)

## 3. 面试高频深挖与真实边界

**1. 自动审改如何防止越改越差或循环重试？** 我会把审稿意见、修订权限、补丁应用和验收拆成四个判断。比如模型说“删除重复情节”，先定位两处证据并验证它们是同一事件。应用时使用当前版本段落锚点，检查不相交补丁和保留约束。修订后比较新增问题和修复证据。正文改过也可能仍待核验。若整轮没有可验证进展，或同一证据基础已经审过，就保留候选、转 `revision_incomplete`，由作者决定。两轮是上限，实际可以第一轮就停。[workflow_review.py](agent_runtime/v2/workflow_review.py#L123) · [revision_safety.py](agent_runtime/v2/revision_safety.py#L139) · [review_stopping.py](agent_runtime/v2/review_stopping.py#L47) · [首轮停止用例](tests/test_v2_review_stopping.py#L139)

**2. 长文本上下文、状态图和原文账本怎样协同？** 以钥匙交接为例，提取保存交接原句、章节和依赖哈希。时间范围与人物说法参与状态投影，显式回忆只进入历史，当前发生才有资格更新持有者。上下文把当前状态、证据事实和中段原文分别送入提示，受场景相关性和预算约束。原文变动后失效哈希会阻止旧事实进入上下文。仍可能发生抽取漏记或错误解释，因此保留来源位置和作者确认，面试现场可以用 `story-graph` 按章界查看。[story.py](agent_runtime/v2/story.py#L110) · [story_graph.py](agent_runtime/v2/story_graph.py#L150) · [context.py](agent_runtime/v2/context.py#L16) · [continuity.py](agent_runtime/v2/continuity.py#L14)

**3. 修改一章后，`edit_impact` 如何判定波及范围？** 先按章节比对文字。若非空行文本和顺序一致，仅视为排版变更，可重定位旧引文和依赖哈希；无法唯一定位就待复核。其余进入语义修改分支，从修改章沿有效事实的依赖边求闭包，已知受影响章重提取。更晚而缺少明确依赖的章节只本地重建索引并保留语义待办。保存合并先前未处理范围，工作流保留全稿主审。可举测试里 (1 → 2 → 3) 的闭包和第 4、5 章的未知分支，场景数字来自假响应测试。[edit_impact.py](agent_runtime/v2/edit_impact.py#L22) · [edit_impact.py 的待办合并](agent_runtime/v2/edit_impact.py#L101) · [五章用例](tests/test_v2_edit_impact.py#L140)

**4. 自定义 Runtime 与 LangGraph 各负责什么？** LangGraph 提供阶段节点调度、作者中断及图检查点。应用 Runtime 定义真正的业务副作用，负责命令、任务状态转换、版本事务、模型请求账本和预算。`Gateway` 响应已入库但节点未提交时，可以复用响应；`operations` 已记结果时可复用业务提交；请求到达供应商但响应未知时暂停等待核对。这个设计可以解释“业务幂等”可承诺的范围。它是本机单实例的实现，跨进程调度吞吐、分布式接管、多供应商质量对比【仓库未记录】。[engine.py](agent_runtime/v2/engine.py#L13) · [worker.py](agent_runtime/v2/worker.py#L19) · [store.py](agent_runtime/v2/store.py#L227) · [gateway.py](agent_runtime/v2/gateway.py#L134)

### 真实投稿与稿费核查

真实投稿次数、平台回执、过稿率、签约、阅读量、付费转化和稿费金额均为**【仓库未记录】**。本包包含稿件导出接口、投稿指南、合规模板与文件打包脚本。工作流引用的 `投稿记录.md` 在本包缺失。面试可表述为「支持生成投稿格式的候选、合规检查和本地导出」。模型用量与预留费用属于系统运行成本，平台验收与稿费需要单独的投稿或结算证据。[WORKFLOW.md](WORKFLOW.md#标准步骤) · [V2 导出接口](agent_runtime/v2/api.py#L434) · [投稿指南](投稿指南_腾讯文档_清洗版.md) · [费用口径](agent_runtime/v2/efficiency.py#L139)

## 4. 简历精炼草稿

项目名称可写「长文本创作 Agent Runtime」。动词应与个人实际负责范围对应，仓库证据支持以下系统能力和结果。

- 面向长文本中断续写，基于 FastAPI、LangGraph、SQLite 实现场景级 Runtime，持久化阶段、请求指纹与预算，支持断点续跑和幂等提交。
- 建设带原文证据和版本哈希的故事状态图，用依赖闭包判定编辑影响，按范围重提取或重建索引，保留待复核章节和历史候选。
- 按任务编译领域 Skill，结合定向补丁校验、审改停机与 Eval 建立质量闭环，交接版通过 1,020 项离线回归。

推荐技术栈为 **Python、FastAPI、Pydantic、LangGraph、SQLite／SqliteSaver、OpenAI 兼容接口、pytest**。如岗位关注端到端应用，可另列 JavaScript 工作台。简历数字出处及测试口径见 §1.1。[依赖锁定文件](requirements-agent-verified.txt) · [前端源码](agent_runtime/static/v2/) · [交接验证记录](GEMINI_先读.md#验证与边界)
