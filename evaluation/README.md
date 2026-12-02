# V2 评测入口

## V3 审稿 A/B 基准

`python -m evaluation.v3_committee_benchmark --suite all --dry-run` 在独立的临时 SQLite 库中运行 36 个变体的两臂对照。生成的 `results.json` 与 `comparison_report.md` 位于 `evaluation/v3_runs/<UTC 时间戳>/`。

`--live` 使用 `.env` 中配置的审稿模型，两臂共用模型及采样或推理设置。通过 OpenAI 官方接口使用 `gpt-6.2-sol` 时，两臂均使用低推理档位。 `--limit 2` 选取首对的正常稿、问题稿各一份。 `--max-budget` 指两臂累计人民币估算预算，默认 5 元，费用未知时保留已有预留。使用其他供应商或缺少项目单价时，通过 `--input-price` 和 `--output-price` 指定每百万 Token 的人民币单价。

缺陷召回要求类别匹配且引文与金标证据重叠。正常稿误报仅统计有原文锚点的因果、重复和视角告警。两组都返回有效结果的样本进入差异台账。离线假响应只验证流程和计算口径。

## 离线复跑

- 全量行为测试：`python -m pytest tests -q -p no:cacheprovider`。
- 重复与离场顺序：`python -m agent_runtime.v2.quality_regression`。14 个匿名样例覆盖确定缺陷、正常对照和待作者判断的复现。结果字段见 [离线回归说明](../docs/quality-regression.md)。
- `fixtures/` 保留测试引用的匿名样例和公开评测样例。`runs/review_reliability_before_20261002/source/review_prompt.py` 是旧审稿提示实现的回归对照，只包含源码。

## 真实模型验收

长文分章工具验证可运行 `python -m evaluation.v3_tool_calling_demo --dry-run`。每个案例只把待审章和人物名录交给模型。历史证据通过故事图与章节摘录取得，报告写入 `evaluation/v3_tool_runs/`。

运行模式可换为 `--live --limit 1 --max-budget 3`，供应商单价沿用审稿 A/B 参数。运行状态、工具输入摘要、预算及角色耗时可通过 `/api/v2/jobs/{job_id}/trace` 查询，时间戳单位为 Unix 秒。SSE 端点 `/events` 使用 `after_id` 或 `Last-Event-ID` 增量读取。

`v2_live.py` 用短篇题材样例跑真实模型并写入隔离的评测目录，使用已配置的供应商，可能计费。`v2_quality_report.py` 可汇总本地已有质量评测的输出。原评测输出留在本机。
