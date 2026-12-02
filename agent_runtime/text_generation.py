"""Text-only chapter output with explicit completion and conservative joining."""
from __future__ import annotations

END_MARKER = "<<<CHAPTER_END>>>"
MAX_CHUNK_CHARS = 1200
MAX_REQUESTS_PER_ACTION = 3


class ChapterContinuationNeeded(ValueError):
    pass


def split_output(text: str) -> tuple[str, bool]:
    text = text.strip()
    lines = text.splitlines()
    complete = bool(lines and lines[-1].strip() == END_MARKER)
    prose = "\n".join(lines[:-1]).rstrip() if complete else text
    if not complete and lines:
        tail = lines[-1].strip()
        if len(tail) >= 3 and END_MARKER.startswith(tail):
            prose = "\n".join(lines[:-1]).rstrip()
    if END_MARKER in prose:
        raise ValueError("正文中出现了错误的结束标记，原文未被替换。")
    if prose.lstrip().startswith(("{", "```")):
        raise ValueError("模型没有按纯正文格式返回。回复已保存，原文未被替换。")
    return prose, complete


def join_continuation(previous: str, new: str) -> str:
    if not previous:
        return new
    if not new:
        return previous
    # Only remove exact repeated boundary text, never fuzzy/semantic matches.
    for overlap in range(min(len(previous), len(new), 4000), 7, -1):
        if previous.endswith(new[:overlap]):
            new = new[overlap:]
            return previous + new
    separator = "\n" if previous[-1:] in "。！？.!?」”\"" else ""
    return previous + separator + new


def source_excerpt(text: str) -> str:
    if len(text) <= 500:
        excerpt = text
    else:
        excerpt = text[:150] + "\n（中间正文省略）\n" + text[-350:]
    return "正文摘录（非模型事件摘要）：\n" + excerpt
