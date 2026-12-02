"""Validation and dependency helpers for optional planning and focused edits."""
import re
from typing import Any


def validate_initial_plan(raw: dict[str, Any] | None) -> dict[str, Any]:
    plan = dict(raw or {})
    allowed = {"clean_title", "lead", "setting_markdown", "outline_markdown", "section_count", "character_names"}
    if set(plan) - allowed:
        raise ValueError("Unknown initial plan fields")
    for key in ("clean_title", "lead", "setting_markdown", "outline_markdown"):
        if key in plan:
            if not isinstance(plan[key], str) or not plan[key].strip() or len(plan[key]) > 30000:
                raise ValueError(f"Invalid initial plan field: {key}")
            plan[key] = plan[key].strip()
    if ("clean_title" in plan) != ("lead" in plan):
        raise ValueError("Initial title and lead must be supplied together")
    if "lead" in plan and not 150 <= len(re.sub(r"\s", "", plan["lead"])) <= 250:
        raise ValueError("Initial lead must contain 150-250 non-whitespace characters")
    if "outline_markdown" in plan:
        if type(plan.get("section_count")) is not int or not 1 <= plan["section_count"] <= 12:
            raise ValueError("Imported outline requires section_count between 1 and 12")
    elif "section_count" in plan:
        raise ValueError("section_count requires an imported outline")
    names = plan.get("character_names", [])
    if not isinstance(names, list) or not all(isinstance(name, str) and name.strip() for name in names):
        raise ValueError("character_names must be non-empty strings")
    if names and "setting_markdown" not in plan:
        raise ValueError("character_names require an imported setting")
    return plan


def setting_document(package: dict[str, Any], body: str) -> str:
    return ("# 设定\n\n- 干净投稿标题：" + str(package.get("clean_title", "")) +
            "\n\n### 主导语\n" + str(package.get("lead", "")) +
            "\n\n## 故事设定\n\n" + body.strip())


def setting_body(document: str) -> str:
    marker = "## 故事设定"
    return document.rsplit(marker, 1)[1].strip() if marker in document else document.strip()


def targeted_intent(message: str) -> tuple[str, str] | None:
    # Only explicit edit requests are routed; questions and comparisons remain chat.
    match = re.fullmatch(r"(?:请)?(?:只改标题|修改标题|修改标题导语|修改设定|更新设定|改设定)[：:]\s*(.+)", message.strip(), re.S)
    if not match:
        return None
    target = "setting" if "设定" in message.split(":", 1)[0].split("：", 1)[0] else "package"
    return target, match.group(1).strip()
