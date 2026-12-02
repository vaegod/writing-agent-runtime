from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

CANONICAL_SKILLS = ("fanqie-short-story", "fanqie-hit-short-story", "story-fanqie-compliance")
GENRE_SKILLS = ()  # Genres are content hints within these skills, not separate skills.
ALL_ALLOWED_SKILLS = frozenset(CANONICAL_SKILLS)


@dataclass(frozen=True)
class SkillDefinition:
    name: str
    path: Path
    description: str
    version_hash: str


class SkillRegistry:
    def __init__(self, skills_root: Path, max_chars: int = 70_000) -> None:
        self.skills_root = skills_root.resolve()
        self.max_chars = max_chars
        self._skills = self._scan()

    def _scan(self) -> dict[str, SkillDefinition]:
        definitions: dict[str, SkillDefinition] = {}
        for name in ALL_ALLOWED_SKILLS:
            path = self.skills_root / name / "SKILL.md"
            if not path.is_file():
                continue
            content = path.read_text(encoding="utf-8-sig")
            frontmatter = _parse_frontmatter(content)
            declared_name = str(frontmatter.get("name") or name).strip()
            if declared_name != name:
                continue
            definitions[name] = SkillDefinition(
                name=name,
                path=path,
                description=str(frontmatter.get("description") or "").strip(),
                version_hash=_short_hash(content),
            )
        return definitions

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._skills))

    def has(self, name: str) -> bool:
        return name in self._skills

    def get(self, name: str) -> SkillDefinition:
        try:
            return self._skills[name]
        except KeyError as exc:
            raise ValueError(f"Skill is not registered: {name}") from exc

    def choose_genre(self, premise: str, genre_hint: str | None = None) -> str | None:
        return None

    def skills_for_phase(self, phase: str, *, premise: str, genre_hint: str | None = None,
                         include_evidence: bool = False) -> tuple[str, ...]:
        # One task-specific entrypoint; no automatic chain of all three skills.
        if phase in {"review", "submission"}:
            name = "story-fanqie-compliance"
        elif phase in {"package", "setting", "outline", "draft"}:
            name = "fanqie-hit-short-story"
        else:
            name = "fanqie-short-story"
        if not self.has(name):
            raise ValueError(f"Required writing skill is missing: {name}")
        return (name,)

    def render_bundle(self, names: Iterable[str], *, phase: str,
                      include_submission_guide: bool = False) -> str:
        limit = min(self.max_chars, 8000 if phase == "review" else 12000)
        parts: list[str] = []

        def append(path: Path, text: str, budget: int) -> None:
            if not path.is_file():
                raise ValueError(f"Required skill reference is missing: {path}")
            original = path.read_text(encoding="utf-8-sig")
            header = f"\n--- TRUSTED SOURCE: {path.relative_to(self.skills_root.parent)} source_hash={_short_hash(original)} ---\n"
            room = min(budget, limit - sum(map(len, parts)))
            if room <= len(header):
                return
            clipped = len(text) > room - len(header)
            marker = "\n[Excerpt trimmed to context budget]" if clipped else ""
            parts.append(header + text[:max(0, room - len(header) - len(marker))] + marker)

        rules = self.skills_root.parent / "本机规则.md"
        if rules.is_file():
            append(rules, rules.read_text(encoding="utf-8-sig"), 4000)
        parts.append("\n优先级：用户具体要求和当前组件输出契约（JSON_CONTRACT 或 OUTPUT_CONTRACT） > 本机规则 > Skill 默认值。只执行本次阶段，不自动联网、不执行命令、不自动全文重写；没有实际证据时不声称平台表现。版本快照属于用户已授权的恢复功能，不是多份终稿交付。\n")
        for name in names:
            definition = self.get(name)
            ref = definition.path.parent / "references"
            text = definition.path.read_text(encoding="utf-8-sig")
            if name == "fanqie-short-story":
                sections = re.split(r"(?m)(?=^#{2,3} )", text)
                keys = ("技能概述", "赛道选择指南", "赛道A", "赛道B", "赛道C", "赛道D", "赛道E", "赛道F", "赛道G", "赛道H", "第5步", "第7步", "第10步", "创作注意事项")
                text = "\n".join(block for block in sections if block.splitlines() and any(key in block.splitlines()[0] for key in keys))
                reference_names = ["hot-genres.md"] if phase == "topic" else ["plot-structures.md"]
            elif name == "fanqie-hit-short-story":
                reference_names = ["editorial-and-deai.md"] if phase == "revision" else ["methodology.md"]
            else:
                reference_names = ["fanqie-policy.md", "review-rubric.md"]
            append(definition.path, text, 5000)
            for filename in reference_names:
                path = ref / filename
                append(path, path.read_text(encoding="utf-8-sig"), 2000)
        if include_submission_guide and phase == "submission":
            guide = self.skills_root.parent / "投稿指南_腾讯文档_清洗版.md"
            append(guide, guide.read_text(encoding="utf-8-sig"), limit)
        return "".join(parts)[:limit].strip()


def _sections(text: str, headings: set[str]) -> str:
    blocks = re.split(r"(?m)(?=^## )", text)
    return "\n".join(block for block in blocks if block.strip()
                     and block.splitlines()[0].removeprefix("## ").strip() in headings)


def _parse_frontmatter(content: str) -> dict[str, str]:
    if not content.startswith("---"):
        return {}
    match = re.match(r"\A---\s*\n(.*?)\n---\s*\n", content, flags=re.DOTALL)
    if not match:
        return {}
    values: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, separator, value = line.partition(":")
        if separator:
            values[key.strip()] = value.strip().strip('"\'')
    return values


def _short_hash(content: str) -> str:
    import hashlib

    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]

