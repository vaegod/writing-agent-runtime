#!/usr/bin/env python3
"""Mechanical audit for Fanqie short-story title candidates.

The score is a first-pass filter, not a traffic prediction.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass


RELATION_TERMS = (
    "丈夫", "老公", "妻子", "婆母", "婆婆", "公公", "父母", "爸妈", "妈妈", "爸爸",
    "儿子", "女儿", "闺蜜", "同事", "室友", "嫡姐", "妹妹", "姐姐", "太子", "夫君",
    "前夫", "男友", "女友", "未婚夫", "秘书", "真千金", "假千金", "婆家", "姐夫",
    "妹夫", "弟媳", "竹马", "亲爹", "太傅", "长公主", "渣夫", "小三", "侄女",
    "邻居", "青梅", "白月光", "同学", "家人", "全家",
)

PRESSURE_TERMS = (
    "逼", "抢", "偷", "改", "换", "夺", "甩", "骂", "罚", "赶", "不让我", "不给",
    "让我滚", "让给", "求婚", "离婚", "断联", "认亲", "背叛", "外室", "小三",
    "不娶", "不救", "绑定", "窃运", "偷空", "强卖", "掌掴", "不留出路",
    "端屎端尿", "改娶", "养外室", "放弃", "缺席", "不联系", "拦门外",
    "只收到", "等我去", "挡刀",
)

OBJECT_TERMS = (
    "钱", "账", "表", "志愿", "名单", "录取", "婚书", "离婚证", "戒指", "房间",
    "床", "病房", "ICU", "空调", "月银", "嫁妆", "聘礼", "房", "车", "门锁",
    "通知书", "证", "贺礼", "衬衫", "饭桌", "合同", "奖学金", "名额",
    "成绩", "高考", "拆迁名单", "宅基地", "公司", "总裁身份", "照片", "大专",
    "伙食费", "石头", "弹幕", "系统", "综艺", "房贷", "股权", "土地", "鱼塘",
    "转账", "银行卡", "申请表", "介绍信", "白玫瑰", "谣言", "出分",
    "挡刀", "端屎端尿", "照护", "护理", "巴黎", "调令", "外派通知", "工牌",
    "抓周盘", "后援表", "补位账", "托育", "辞职", "婴儿房",
)

NODE_TERMS = (
    "当天", "那天", "婚礼", "认亲宴", "回门", "殿选", "高考", "录取", "离婚证",
    "新婚夜", "求婚", "生日", "葬礼", "满月宴", "订婚", "前夜", "三年后",
    "关闭后", "出国后", "恢复记忆后", "重生回", "走错", "婚礼上", "宴上",
    "出分", "留学五年", "一觉醒来", "抓周", "复工", "外派", "升职",
)

ACTION_TERMS = (
    "我退", "我断", "我收回", "我拒", "我停", "我走", "我离开", "我改", "我删",
    "我换", "我不", "我直接", "我带", "我求", "我淡定", "我连夜", "我亲手",
    "我成", "我将", "我撤", "我反手", "我母凭", "我也养", "我听不懂",
    "我彻底", "我一句话", "我重生", "我不随军", "我用", "我被", "我躺",
    "我飞", "我直接连夜飞", "我辞职", "我退群", "我把", "我发进群",
)

RESULT_TERMS = (
    "慌了", "傻眼", "崩溃", "悔疯", "疯了", "安静", "爆红", "成了", "救星",
    "认下", "红耳", "第一次", "母凭子贵", "白月光", "杀疯", "奔现", "喊我妈咪",
    "消失了", "彻底疯了",
)

EVIDENCE_TERMS = (
    "一句话", "同学", "电话", "弹幕", "成绩", "录取", "名单", "打分表", "转账",
    "照片", "证", "ICU", "通知", "系统", "账", "高考", "出分", "监控",
    "调令", "外派通知", "补位账", "后援表", "托育",
)

ROLE_TRANSFER_TERMS = (
    "改娶", "弟媳", "总裁身份", "成了", "救星", "白月光", "母凭子贵", "喊我妈咪",
    "认下", "随军", "大专", "公司", "真千金", "长公主", "太子",
)

MYSTERY_HOOK_TERMS = (
    "打分表", "弹幕", "系统", "石头", "消失", "无人", "蛐蛐", "刺鼻", "天黑",
    "遇祯心", "微醺", "阴湿", "失忆", "恢复记忆", "走错", "不光彩", "玩笑话",
    "较真", "母凭子贵", "白月光", "抓周盘", "调令", "补位账",
)

ABSTRACT_TERMS = (
    "真心", "亏欠", "深情", "错爱", "命运", "救赎", "余生", "遗憾", "宿命",
)

REVEAL_SPEND_TERMS = (
    "真相大白", "身败名裂", "锒铛入狱", "判刑", "跪求原谅", "全网道歉",
    "我送他进监狱", "我让他们付出代价", "大结局", "反杀成功",
)

FORMULA_RISK_PATTERNS = (
    "我没吵",
    "所有人等着看我",
    "我笑了",
    "我不装了",
)


@dataclass
class AuditResult:
    title: str
    score: int
    lane: str
    hits: list[str]
    flags: list[str]


def clean_title(line: str) -> str:
    line = line.strip()
    line = re.sub(r"^\s*[-*+]\s*", "", line)
    line = re.sub(r"^\s*\d+[.)、]\s*", "", line)
    line = line.strip(" \t\r\n《》")
    return line


def has_any(title: str, terms: tuple[str, ...]) -> bool:
    return any(term in title for term in terms)


def classify_lane(title: str) -> str:
    if has_any(title, ("每月", "转账", "伙食费", "2.7亿", "1.8万", "4桌", "25分钟", "百亿", "账", "银行卡")):
        return "数字/钱账异常"
    if has_any(title, ("连夜飞", "离婚证", "不赴", "出国后", "退寝", "拒签", "删")):
        return "冷退出"
    if has_any(title, ("弹幕", "系统", "重生", "未来", "失忆", "恢复记忆")):
        return "预知/记忆机制"
    if has_any(title, ROLE_TRANSFER_TERMS):
        return "身份/资源转位"
    if has_any(title, ("婚礼", "求婚", "认亲宴", "离婚证", "高考", "录取", "随军", "出国后", "走错")):
        return "不可逆节点"
    if has_any(title, ("不让我", "不留出路", "开空调", "端屎端尿", "拦门外")):
        return "关系压迫反手"
    if has_any(title, ("我反手", "我将", "划掉", "挖鱼塘", "我也养", "我听不懂")):
        return "规则反噬"
    if len(title) <= 10 or has_any(title, MYSTERY_HOOK_TERMS):
        return "谜面短钩"
    return "直接冲突"


def audit(title: str) -> AuditResult:
    score = 0
    lane = classify_lane(title)
    hits: list[str] = []
    flags: list[str] = []

    length = len(title)
    relation = has_any(title, RELATION_TERMS)
    pressure = has_any(title, PRESSURE_TERMS)
    obj = has_any(title, OBJECT_TERMS)
    node = has_any(title, NODE_TERMS)
    action = has_any(title, ACTION_TERMS) or ("我" in title and has_any(title, ("退", "断", "收回", "拒", "停", "走", "离开", "删", "换", "带", "求")))
    result = has_any(title, RESULT_TERMS)
    evidence = has_any(title, EVIDENCE_TERMS)
    role_transfer = has_any(title, ROLE_TRANSFER_TERMS)
    mystery_hook = len(title) <= 10 or has_any(title, MYSTERY_HOOK_TERMS)

    if relation and pressure:
        score += 2
        hits.append("关系压力")
    elif relation or pressure:
        score += 1
        hits.append("压力半显")

    if obj:
        score += 2
        hits.append("具体物件/资源")

    if node:
        score += 1
        hits.append("不可逆节点")

    if action:
        score += 2
        hits.append("主角动作")

    if result:
        score += 1
        hits.append("后果反差")

    if evidence:
        score += 1
        hits.append("证据/线索")

    if role_transfer:
        score += 1
        hits.append("身份/资源转位")

    if mystery_hook and not (relation and pressure):
        score += 1
        hits.append("谜面钩子")

    if (8 <= length <= 30 and ("，" in title or "," in title)) or 8 <= length <= 24:
        score += 1
        hits.append("一口气可读")
    elif length > 36:
        flags.append("过长，移动端认知负担高")
    elif length < 6:
        flags.append("过短，冲突可能不够清楚")

    if obj and (node or has_any(title, ("三年", "五年", "每月", "第一次", "旧账", "账本"))):
        score += 1
        hits.append("旧账可展开")

    if re.search(r"[!?！？。；;]$", title):
        flags.append("末尾标点不适合书名卡片")

    if "《" in title or "》" in title:
        flags.append("含书名号，投稿标题需去掉")

    if has_any(title, ABSTRACT_TERMS) and not obj:
        flags.append("抽象情绪多，缺少可见锚点")
        score = max(0, score - 1)

    if has_any(title, REVEAL_SPEND_TERMS):
        flags.append("疑似提前花掉最终反击/惩罚")
        score = max(0, score - 2)

    if result:
        flags.append("结果词已外露，付费点需换成验证/过程新问题")

    if mystery_hook and score < 6:
        flags.append("谜面标题需靠导语首屏补清关系和代价")

    if sum(ch.isdigit() for ch in title) >= 5:
        flags.append("数字较多，确认每个数字都改变 stakes")

    if has_any(title, FORMULA_RISK_PATTERNS):
        flags.append("常见公式风险，需用具体前提支撑")

    return AuditResult(title=title, score=min(score, 10), lane=lane, hits=hits, flags=flags)


def read_titles(args: argparse.Namespace) -> list[str]:
    items: list[str] = []
    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            items.extend(f.readlines())
    if args.titles:
        items.extend(args.titles)
    if not items and not sys.stdin.isatty():
        items.extend(sys.stdin.readlines())
    return [t for t in (clean_title(x) for x in items) if t]


def markdown(results: list[AuditResult]) -> str:
    lines = [
        "Score is a mechanical title filter, not a traffic prediction.",
        "",
        "| # | Score | Lane | Title | Hits | Flags |",
        "|---:|---:|---|---|---|---|",
    ]
    for i, r in enumerate(results, 1):
        lines.append(
            f"| {i} | {r.score} | {r.lane} | {r.title} | {', '.join(r.hits) or '-'} | {', '.join(r.flags) or '-'} |"
        )
    return "\n".join(lines)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Audit Fanqie short-story title candidates.")
    parser.add_argument("titles", nargs="*", help="Title candidates. If omitted, read stdin.")
    parser.add_argument("--file", help="UTF-8 text file with one title per line.")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of Markdown.")
    args = parser.parse_args()

    titles = read_titles(args)
    results = [audit(title) for title in titles]
    results.sort(key=lambda x: x.score, reverse=True)

    if args.json:
        print(json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2))
    else:
        print(markdown(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
