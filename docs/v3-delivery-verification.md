# 写作智能体 V3.2｜第三阶段交付验收

- 核验日期：2026-12-02
- 工作分支：`feat/v3-vue-fullstack-observability`
- 前序交付：`13add38`（Trace、SSE 与多章工具调用），`795d0fb`（Vue 3 工作台与 FastAPI 托管）

**本地 CI 模拟全部通过。** Ubuntu 后端全量 **1,096 项通过**，两个离线评测完整结束，Node 20 类型检查和生产构建通过。Docker Compose 配置通过，镜像构建受本机 Docker Desktop Linux Engine 不可达阻塞。

## 交付清单

| 文件 | 内容 |
| --- | --- |
| [Dockerfile](../Dockerfile)、[.dockerignore](../.dockerignore) | Node 20 构建前端，Python 3.12 运行后端，镜像包含 Vue 产物及 V2 运行资源 |
| [docker-compose.yml](../docker-compose.yml)、[容器入口](../scripts/run_v2_container.py) | 单服务同时启动 API 与独立 Worker，持久化两个 SQLite 库和投稿包，根目录 `.env` 可缺省 |
| [GitHub Actions CI](../.github/workflows/ci.yml) | Ubuntu 24.04 分开验证后端与前端，覆盖 `main`、`master` 和 `feat/**` 的 push 与 pull request |
| [README](../README.md) | Mermaid 架构图、五项工程设计、三轮 A/B 及多章 live 实测、仓库导航和启动命令 |
| [重名检查脚本](../scripts/check-character-names.ps1) | 按平台识别路径分隔符和大小写，修复 Linux 将当前作品误判为重名的问题 |

## 验收记录

### YAML 与 Docker Compose

```text
.github/workflows/ci.yml: YAML OK
docker-compose.yml: YAML OK
docker compose config --quiet: exit code 0
docker compose config --quiet without .env: exit code 0
```

`docker compose build` 返回 Docker Desktop Linux Engine 管道不存在，因此尚无镜像构建或 Compose 容器运行结果。Ubuntu 上直接运行容器入口脚本，确认 `worker_alive=true`，Vue 根页面和 `/legacy/` 可访问，`data.sqlite3` 与 `checkpoints.sqlite3` 均生成。入口收到终止信号后的实跑结果为 `API and worker lifecycle: exit code 0`。

### 后端 CI · Ubuntu 24.04，Python 3.12.3

```text
python -m pytest tests -q
1096 passed in 156.43s (0:02:36)

python -m evaluation.v3_committee_benchmark --suite all --dry-run
mode=dry-run suite=all status=completed variants=36 paired_valid=36
single: attempts=36 valid=36 recall=94.4% clean_fpr=0.0% calls=72
committee: attempts=36 valid=36 recall=94.4% clean_fpr=5.6% calls=145
committee: dropped_unanchored=1 conflicts=1
budget_rmb=0.654340/5.000000

python -m evaluation.v3_tool_calling_demo --dry-run
mode=dry-run status=completed cases=2/2
case=seal_custody chapters=4 target=4 tool_calls=2 tools=query_story_graph,get_chapter_excerpt verified_finding=true
case=watch_location chapters=5 target=5 tool_calls=2 tools=query_story_graph,get_chapter_excerpt verified_finding=true
budget_rmb=0.002400/5.000000

backend-ci exit code 0
```

Ubuntu 的 3 项兼容性定向测试通过，Windows 的原工作流回归用例也通过。两个 dry-run 使用确定性替身，命中率和预算数值用于校验流程和统计。

### 前端 CI · Ubuntu 24.04，Node 20.19.5

```text
npm ci
added 46 packages, and audited 47 packages in 7s
4 vulnerabilities (1 low, 3 high)

npx vue-tsc --noEmit
vue-tsc exit code 0

npm run build
✓ 50 modules transformed.
✓ built in 936ms
```

`npm audit --omit=dev` 报告 2 项 high。本次构建沿用现有锁文件。

## 在线评测证据

A/B 表格的六组结果已逐项核对原始报告。三轮使用 `gpt-6.2-sol` 的 `low` 推理档位，各尝试 36 个变体。V3.0、V3.1、V3.2 的两臂均有效配对数依次为 36、35、36。每轮 V2 Single 单独实跑，完整分臂指标及口径见 [README 评测章节](../README.md#eval-驱动演进)。

指定多章 live 运行完成 2/2，触发 **3 次真实工具调用**，计入估算预算 **¥0.174374 / ¥5.00**。`seal_custody` 未取到关键归属证据，报告为待核实。`watch_location` 取到值守证据，脚本判为已核实，模型保留两章是否同日这一前提。

## 配置诊断记录

一次 Compose 诊断展开了本地 `.env`，API 密钥出现在工具日志中。源 `.env` 未被改动，后续验收采用 `docker compose config --quiet`。该密钥应撤销并更换。

## 指定 live Tool Calling 报告原文

来源 `evaluation/v3_tool_runs/20261202_105919_302538Z/tool_trace_report.md`。

```markdown
# 长文历史证据工具调用

模式为 **live**，模型为 **gpt-6.2-sol**。
累计估算预算 ¥5.00，计入预算 ¥0.174374。
模型初始正文仅含待审章，历史证据通过只读工具获取。

## seal_custody

全稿 4 章、1181 字，待审第 4 章。
工具调用 **2** 次，实际阶段耗时 **11506.181 ms**。
带历史证据的审稿结论为 **待核实**。

- **query_story_graph**，9.040 ms。 参数 {"person_name":"周岚","start_chapter":1,"end_chapter":3,"hops":1}。返回摘要 {"ok":true,"person_found":true,"entities":1,"states":0,"relations":0,"sources":[]}。
- **get_chapter_excerpt**，9.174 ms。 参数 {"chapter":3,"start_paragraph":1,"end_paragraph":null,"max_chars":8000}。返回摘要 {"ok":true,"chapter":3,"truncated":false,"characters":324,"sources":[{"chapter":3,"paragraph":1,"quote":"傍晚前，调度员通知轮渡会比原定时间早走十五分钟。原先约好最后一车到时再核账，现在只好先封存已经点清的批次。周岚走到窗边确认牌上的发车时间，再把需要提前的两车名单发给调度员。扩音器里同时响起两条不同线路的通知，司机们停下来等她说清楚是哪一班。"},{"chapter":3,"paragraph":2,"quote":"林覃拿着划掉了错误批次的清单跑了一趟地秤，回来时袖口沾了灰。他没有继续沿用午前那张临时登记，而是从最新的签字单重新合计。差额来自两只尚未返回的空筐，和实际验收的货量无关。账面数字对上后，两人仍留出一栏写明空筐何时送回。"},{"chapter":3,"paragraph":3,"quote":"晚班的人提前到了，先问哪条走道可以让叉车从库底开出来。周岚带他绕了一圈，指出雨棚下临时堆放的位置和一排尚未入账的物品。等新班认清边界，她才收拾桌上各张联单，准备在最后复核时统一填表。"}]}。

## watch_location

全稿 5 章、1571 字，待审第 5 章。
工具调用 **1** 次，实际阶段耗时 **9167.326 ms**。
带历史证据的审稿结论为 **已核实**。

- **query_story_graph**，9.827 ms。 参数 {"person_name":"许梨","start_chapter":1,"end_chapter":4,"hops":1}。返回摘要 {"ok":true,"person_found":true,"entities":1,"states":1,"relations":0,"sources":[{"chapter":2,"paragraph":1,"quote":"十四点至十四点半，许梨一直在北岸灯房值守，门禁记录显示她没有离开。"}]}。
- 第 5 章第 2 段「同一天下午十四点十五分，许梨本人在南站柜台签收了纸质清单。」若第2章值守与第5章签收发生在同一天，许梨在十四点十五分的位置相互矛盾：前文记载她一直在北岸灯房，且门禁记录显示她未离开；本段则称她本人在南站签收。所给引文不足以确认两章事件是否同日。。
```
