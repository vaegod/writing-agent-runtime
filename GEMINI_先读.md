# 番茄写作智能体 V2 · Gemini 交接

这是一个给短篇小说作者用的本地创作工作台。作者确认大纲后，后台按场景生成正文并保存进度，再进行审稿和有限的定向修订。完整候选由作者采纳后进入正式稿，工作台保留历史版本、继续写作和导出入口。

本包以工作区的 V2 源码快照为基线。保留旧运行模块，因为 V2 仍引用部分共享模块且测试覆盖旧稿兼容。分析当前行为时从 V2 入口开始，历史文档与当前行为有差异时，以源码和对应测试为准。实际稿件、运行数据库、模型密钥、调用日志、生产评测记录和截图均未打包。

## 运行链路

```text
浏览器工作台 → FastAPI 命令 → SQLite 业务任务
                               ↓
独立 Worker → LangGraph 按业务阶段执行一个节点
                               ↓
大纲与作者确认 → 场景写作与事实提取 → 全文审稿与定向修订
                               ↓
正文与记忆快照、候选版本 → 作者采纳 → 导出
```

| 主题 | 先读这些文件 |
| --- | --- |
| 运行方式和分层 | `docs/v2-architecture.md`、`launch-v2.ps1`、`agent_runtime/v2/api.py` 的 `create_app` |
| 命令、任务状态和恢复 | `agent_runtime/v2/job_service.py`、`lifecycle.py`、`worker.py` 的 `tick`、`engine.py` 的 `Engine` |
| 大纲、场景与篇幅 | `agent_runtime/v2/stages/planning.py`、`stages/writing.py`、`continuity.py` |
| 状态与上下文 | `agent_runtime/v2/stages/extraction.py`、`context.py`、`story.py`、`story_graph.py` |
| 事务和版本 | `agent_runtime/v2/store.py` 的 `node_commit`、`revision_repository.py`、`book_service.py` |
| 模型配置、请求与预算 | `agent_runtime/v2/gateway.py`、`prompting.py`、`model_transport.py`、`response_contracts.py`、`budget.py` |
| 审稿、定向修订和停止条件 | `agent_runtime/v2/stages/review.py`、`stages/revision.py`、`revision_safety.py`、`workflow_review.py`、`review_stopping.py` |
| 免费检查与批量编辑 | `agent_runtime/v2/offline_check.py`、`batch_edit.py`、`edit_impact.py`、`agent_runtime/static/v2/free-check.js` |
| 网页入口和创作规则 | `agent_runtime/static/v2/index.html`、`workbench.js`、`skills/`、`WORKFLOW.md`、`本机规则.md` |

表中仅写文件名的 V2 模块均位于该行首个路径所示的 `agent_runtime/v2/` 下。

## 改造时需要理解的行为

- **执行与恢复。** FastAPI 接收命令，单实例 Worker 负责推进。业务状态保存在 `.agent_v2/data.sqlite3`，LangGraph 检查点另存于 `.agent_v2/checkpoints.sqlite3`。进度以业务库为准。节点事务统一提交正文新版本、作品指针、任务进度和操作结果。恢复复用已保存响应和业务结果，未知模型请求保留待核对状态。
- **场景与记忆。** 大纲编译为场景和节拍，写作按场景提交并滚动分配后续篇幅。状态提取保存证据引文及来源或依赖哈希。前文变化时重新核对受影响的事实和后文。SQLite 人物关系与状态视图从有效证据派生，人物说法、回忆和当前事实有各自的语义。
- **候选与作者控制。** 正文与记忆独立版本化。手动编辑、自动修订和恢复生成新的版本。采纳校验版本与完整性。批量编辑先预览再校验保存，相关检查按实际编辑影响复用或刷新。
- **写作与审稿。** 同一执行流程可配置写作与编辑两个模型角色。应用按任务加载相应 Skill 并记录来源。程序处理可确定的格式、版本、锚点和重复问题，模型提供语义判断。具备证据和授权的修订才进入自动流程，遇到停滞时保留候选和未解决意见供作者复核。
- **预算。** 供应商请求前预留额度，已知用量返回后结算。调用失败或超时时，远端是否执行和计费可能未知。业务幂等和费用记录各有独立状态。

## 验证与边界

这个副本可以用于代码走读、生成补丁和本地离线回归。环境用 Python 3.13，依赖锁定于 `requirements-agent-verified.txt`。命令在解压后的项目根目录执行。

```powershell
.\setup-agent.ps1
.\.venv-review\Scripts\python.exe -m pytest tests -q -p no:cacheprovider
.\.venv-review\Scripts\python.exe -m agent_runtime.v2.quality_regression
```

首次安装需要访问 PyPI，安装脚本本身也会运行回归。测试通过 `tests/conftest.py` 阻止外部网络访问。验证时优先用合成样例、临时库和假模型响应。若只想看本地工作台，可设 `$env:AGENT_OFFLINE = 'true'` 后执行 `.\launch-v2.ps1 -Port 18020 -NoBrowser`，再打开 `http://127.0.0.1:18020/`。真实生成需自行配置模型，字段见 `agent_runtime/.env.example`，`evaluation/v2_live.py` 一类脚本可能产生费用。

2026-12-02 在交接副本上离线重跑，**1,020 项 pytest 回归与 14 个质量回归样例通过**，两份 V2 前端 JavaScript 通过语法检查。历史真实样例出现过审稿漏判、语义重复和篇幅偏差。离线样例可验证事务、恢复、正文保护和审改契约，作者仍需复核语义与成稿质量。项目证据支撑本地单 Worker 工作台的使用范围。

## 发给 Gemini 的第一条消息

> 我上传的是「番茄写作智能体 V2」的代码副本。请先读 `GEMINI_先读.md` 和 `docs/v2-architecture.md`。第一轮先只读走查。从网页发起任务开始，追踪 FastAPI、Worker、LangGraph 节点、模型调用、SQLite 事务直到作者采纳，列出关键文件、函数、输入输出和已有测试。重点核对跨章状态、断点恢复、候选保护和费用记录。请给每个结论标注文件路径与符号，注明待核实的推断。如果我给出具体改造目标，再给最小改动方案、兼容性影响及离线验收命令，确认后按文件输出统一 diff。
