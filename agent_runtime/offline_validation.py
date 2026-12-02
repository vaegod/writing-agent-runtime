"""Read-only checks on current source text; never calls a model or edits prose."""
import re

from .duplicate_check import scan_text
from .story_state import body_sections, text_hash


def validate_body(text: str, *, target: int | None = None, expected_sections: int | None = None,
                  submission: bool = False) -> dict:
    checks = []
    try:
        sections = body_sections(text)
        valid = bool(sections) and list(sections) == list(range(1, len(sections) + 1)) and all(sections.values())
        checks.append({"name": "section_markers", "passed": valid,
                       "detail": "章节应从 1 连续编号，且每节有正文"})
    except ValueError as exc:
        sections = {}
        checks.append({"name": "section_markers", "passed": False, "detail": str(exc)})
    chars = len(re.sub(r"\s", "", text))
    if expected_sections is not None:
        checks.append({"name": "section_count", "passed": len(sections) == expected_sections,
                       "detail": f"当前 {len(sections)} 节；大纲计划 {expected_sections} 节"})
    if target is not None:
        checks.append({"name": "length", "passed": .8 * target <= chars <= 1.2 * target,
                       "detail": f"当前 {chars} 个非空白字符；目标 {target}"})
    duplicate = scan_text(text)
    checks.append({"name": "duplicate_text", "passed": duplicate["passed"],
                   "detail": "按词面相似度和重复句检查；不证明没有语义重复"})
    if submission:
        checks.append({"name": "no_blank_lines", "passed": all(line.strip() for line in text.strip().splitlines()),
                       "detail": "导出正文不应有空行"})
    return {"source_hash": text_hash(text), "chars": chars, "section_count": len(sections),
            "passed": bool(text.strip()) and all(check["passed"] for check in checks),
            "checks": checks, "duplicates": duplicate,
            "model_calls": 0, "semantic_quality": "not_evaluated"}
