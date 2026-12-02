from __future__ import annotations

import re


_MARKER_RE = re.compile(r"^\s*(?:\*\*)?(\d{1,3})(?:\*\*)?\s*$")
_SECTION_HEADING_RE = re.compile(r"^\s*第\s*\d+\s*[节章节回].*$")
_PLANNING_TERMS = (
    "正文重写方案",
    "重写策略",
    "执行计划",
    "请确认是否采纳",
    "正文创作即刻开始",
    "交付方式",
    "字数目标",
    "内容扩充点",
    "格式规范",
)


def normalize_submission_body(text: str) -> str:
    """Return a clean, numbered, no-blank-line submission body.

    Model replies occasionally contain a planning preamble, Markdown headings,
    duplicated chapter markers, or several numbered sections in one response. This
    parser keeps the actual numbered story segments, renumbers them consecutively,
    and leaves the original source untouched until the caller writes the result.
    """

    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    markers = [(index, int(match.group(1))) for index, line in enumerate(raw_lines) if (match := _MARKER_RE.match(line))]
    if not markers:
        return _join_clean_lines(raw_lines)

    first_story = 0
    for marker_index, (line_index, _) in enumerate(markers):
        segment_end = markers[marker_index + 1][0] if marker_index + 1 < len(markers) else len(raw_lines)
        if not _looks_like_planning(raw_lines[line_index + 1 : segment_end]):
            first_story = marker_index
            break
    else:
        first_story = len(markers)

    sections: list[list[str]] = []
    for marker_index in range(first_story, len(markers)):
        start = markers[marker_index][0] + 1
        end = markers[marker_index + 1][0] if marker_index + 1 < len(markers) else len(raw_lines)
        cleaned = _clean_lines(raw_lines[start:end])
        if cleaned:
            sections.append(cleaned)

    if not sections:
        return _join_clean_lines(raw_lines)
    output: list[str] = []
    for number, section in enumerate(sections, start=1):
        output.append(str(number))
        output.extend(section)
    return "\n".join(output).rstrip() + "\n"


def normalize_draft_section(content: str, number: int) -> str:
    """Normalize one model draft response before appending it to 正文.md."""

    if _looks_like_planning(content.splitlines()) or len(_MARKER_RE.findall(content)) > 1:
        normalized = normalize_submission_body(content)
        sections = _numbered_sections(normalized)
        if sections:
            return "\n".join(sections.get(number) or next(iter(sections.values()))).strip()
    return _join_clean_lines(content.splitlines()).strip()


def _numbered_sections(text: str) -> dict[int, list[str]]:
    lines = text.splitlines()
    markers = [(index, int(match.group(1))) for index, line in enumerate(lines) if (match := _MARKER_RE.match(line))]
    result: dict[int, list[str]] = {}
    for marker_index, (line_index, number) in enumerate(markers):
        end = markers[marker_index + 1][0] if marker_index + 1 < len(markers) else len(lines)
        content = _clean_lines(lines[line_index + 1 : end])
        if content:
            result[number] = content
    return result


def _clean_lines(lines: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("```"):
            continue
        if _MARKER_RE.match(line) or _SECTION_HEADING_RE.match(line):
            continue
        if line.startswith("#"):
            continue
        if _is_planning_line(line):
            continue
        cleaned.extend(_split_long_line(line))
    return [line for line in cleaned if line]


def _join_clean_lines(lines: list[str]) -> str:
    cleaned = _clean_lines(lines)
    return "\n".join(cleaned).rstrip() + ("\n" if cleaned else "")


def _split_long_line(line: str) -> list[str]:
    if len(line) <= 600:
        return [line]
    parts = re.split(r"(?<=[。！？；])(?=[\u3400-\u9fff“‘\"“])", line)
    return [part.strip() for part in parts if part.strip()]


def _looks_like_planning(lines: list[str]) -> bool:
    return any(_is_planning_line(line.strip()) for line in lines[:40])


def _is_planning_line(line: str) -> bool:
    clean = line.strip().strip("*").strip()
    for term in _PLANNING_TERMS:
        escaped = re.escape(term)
        if re.fullmatch(r"(?:#{1,6}\s*|[-*]\s*)?" + escaped + r"\s*[:：]?", clean):
            return True
        if re.match(r"^(?:#{1,6}\s*|[-*]\s*)" + escaped + r"(?:[:：\s]|$)", clean):
            return True
    return False
