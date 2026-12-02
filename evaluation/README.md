# V2 评测入口

## 离线复跑

- 全量行为测试：`python -m pytest tests -q -p no:cacheprovider`。
- 重复与离场顺序：`python -m agent_runtime.v2.quality_regression`。14 个匿名样例覆盖确定缺陷、正常对照和待作者判断的复现。结果字段见 [离线回归说明](../docs/quality-regression.md)。
- `fixtures/` 保留测试引用的匿名样例和公开评测样例。`runs/review_reliability_before_20261002/source/review_prompt.py` 是旧审稿提示实现的回归对照，只包含源码。

## 真实模型验收

`v2_live.py` 用短篇题材样例跑真实模型并写入隔离的评测目录，使用已配置的供应商，可能计费。`v2_quality_report.py` 可汇总本地已有质量评测的输出。原评测输出留在本机。
