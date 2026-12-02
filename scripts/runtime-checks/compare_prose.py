#!/usr/bin/env python3
"""Compare two UTF-8 Chinese prose files and emit mechanical regression signals."""

from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter
from pathlib import Path


GENERIC_PATTERNS = {
    "那一刻我终于明白": r"那一刻[，,]?我终于明白",
    "命运的齿轮": r"命运的齿轮",
    "空气仿佛凝固": r"空气仿佛凝固",
    "无形的手攥紧心脏": r"(?:心脏|心口).{0,8}无形的手.{0,6}(?:攥|捏|扼)",
    "不是而是结构": r"不是.{1,24}而是",
    "这一刻才意识到": r"(?:直到)?这一刻[，,]?(?:我|他|她)?才(?:终于)?意识到",
}


def read_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8-sig")


def sentences(text: str) -> list[str]:
    parts = re.split(r"[。！？!?…]+", text)
    return [re.sub(r"\s+", "", part) for part in parts if re.sub(r"\s+", "", part)]


def normalize_opening(item: str) -> str:
    """Remove common Markdown and quotation noise before comparing openings."""
    return re.sub(r'^[\s#>*_=`~—\-“”"「」『』‘’]+', "", item)[:4]


def repeated_openings(items: list[str]) -> dict[str, int]:
    openings = (normalize_opening(item) for item in items if len(item) >= 8)
    counts = Counter(opening for opening in openings if len(opening) == 4)
    return dict(sorted(((key, value) for key, value in counts.items() if value >= 3), key=lambda pair: (-pair[1], pair[0])))


def collect_stats(text: str) -> dict[str, object]:
    raw_lines = text.splitlines()
    nonblank_lines = [line for line in raw_lines if line.strip()]
    compact = re.sub(r"\s+", "", text)
    sentence_items = sentences(text)
    lengths = [len(item) for item in sentence_items]
    dialogue_lines = sum(1 for line in nonblank_lines if line.lstrip().startswith(("“", '"', "「", "『")))
    first_person = len(re.findall(r"我(?:们|的|却|也|才|没|不|要|想|看|听|说|问|答)?", text))
    pattern_counts = {name: len(re.findall(pattern, text)) for name, pattern in GENERIC_PATTERNS.items()}

    return {
        "non_whitespace_chars": len(compact),
        "han_chars": len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", text)),
        "lines": len(raw_lines),
        "blank_lines": sum(1 for line in raw_lines if not line.strip()),
        "paragraphs": len(nonblank_lines),
        "sentences": len(sentence_items),
        "mean_sentence_chars": round(statistics.mean(lengths), 2) if lengths else 0,
        "sentence_length_stdev": round(statistics.pstdev(lengths), 2) if len(lengths) > 1 else 0,
        "dialogue_line_ratio": round(dialogue_lines / len(nonblank_lines), 4) if nonblank_lines else 0,
        "first_person_per_1000_chars": round(first_person * 1000 / len(compact), 2) if compact else 0,
        "repeated_sentence_openings": repeated_openings(sentence_items),
        "generic_pattern_counts": pattern_counts,
    }


def numeric_delta(before: object, after: object) -> object:
    if isinstance(before, (int, float)) and isinstance(after, (int, float)):
        return round(after - before, 4)
    return None


def load_facts(args: argparse.Namespace) -> list[str]:
    facts = list(args.fact or [])
    if args.fact_file:
        facts.extend(line.strip() for line in Path(args.fact_file).read_text(encoding="utf-8-sig").splitlines() if line.strip())
    return list(dict.fromkeys(facts))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", help="UTF-8 source text before revision")
    parser.add_argument("after", help="UTF-8 source text after revision")
    parser.add_argument("--fact", action="append", default=[], help="Required literal fact; repeat as needed")
    parser.add_argument("--fact-file", help="UTF-8 file with one required literal fact per line")
    args = parser.parse_args()

    before_text = read_text(args.before)
    after_text = read_text(args.after)
    before_stats = collect_stats(before_text)
    after_stats = collect_stats(after_text)
    deltas = {
        key: numeric_delta(before_stats[key], after_stats[key])
        for key in before_stats
        if numeric_delta(before_stats[key], after_stats[key]) is not None
    }

    fact_results = []
    for fact in load_facts(args):
        in_before = fact in before_text
        in_after = fact in after_text
        if in_before and in_after:
            status = "preserved"
        elif in_before and not in_after:
            status = "missing_after_revision"
        elif not in_before and in_after:
            status = "introduced_after_revision"
        else:
            status = "not_found_in_either"
        fact_results.append({"fact": fact, "before": in_before, "after": in_after, "status": status})

    result = {
        "before_file": str(Path(args.before).resolve()),
        "after_file": str(Path(args.after).resolve()),
        "before": before_stats,
        "after": after_stats,
        "numeric_deltas_after_minus_before": deltas,
        "required_facts": fact_results,
        "interpretation_note": "Mechanical signals locate passages for review; they do not prove AI authorship or literary quality.",
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
