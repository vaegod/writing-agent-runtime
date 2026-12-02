# 重复与离场顺序：离线回归

日期：2026-10-16。

## 本轮范围

将本次确认的入场重复、提前离场与驶离后再次走向车门，以及章尾文字复用，整理成14个最小化改写样例：3个确定缺陷、9个正常对照、2个需要作者判断的文字复用。人物、地点和措辞已经替换，公开样例不含作品全文、密钥、生产数据库标识或本机路径。

样例位于 `evaluation/fixtures/v2_repetition_departure.json`，包含正文输入和独立的 `judge_only` 私有标签。正常对照覆盖单次入场、排练复现、正确离场顺序、明确返回现场、回忆、尚未执行的计划、副歌与对白呼应。章尾和总结的逐字复用只标记 `author_review`，没有作者授权时不能登记为可自动删除的硬伤。

## 结果应怎样理解

`offline_contract_gate=passed` 只表示样例、评分边界、正常保留和错误候选拒绝通过。参考修改按私有标签生成，不是模型产出的修订，不能据此声称模型修订成功率100%。

初版报告中的 `premature_departure` 与 `approach_after_departure` 未被机械规则识别，已如实列出。随后按作者要求补上“已上车、已驶离、又走向车门”的窄范围检查，这两个固定样例现均被检出，最新报告 `current_mechanical_rule_gaps=[]`。规则的正常对照、接入位置与范围见 [离场顺序检查](departure-order-check.md)。这不表示所有提前离场或跨章语义问题都已覆盖。

`real_model_quality.status=not_measured`，precision、recall、false_positive_rate和repair_success_rate均为null。`release_quality_gate=not_established`，表示尚未建立真实模型质量发布结论。这批是由已知问题制作的回归集，不是独立盲测集，也不代表其他题材的效果。
