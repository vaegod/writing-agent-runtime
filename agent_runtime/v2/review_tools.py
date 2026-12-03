"""Review tools over a pinned V2 manuscript snapshot.

Create a fresh tool set for each agent run. The limit is shared across tools
and counts validated calls that start execution, including failed lookups.
"""

from __future__ import annotations

from copy import deepcopy
from functools import wraps
from inspect import signature
import json
from threading import Lock
from typing import Annotated, Callable, ParamSpec, TypeVar

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .chapter_retrieval import paragraph_offsets
from .departure import departure_conflicts
from .primitives import digest
from .repetition import adjacent_copies
from .store import Store
from .story_graph import project, projection_key, view
from .trace import trace_span


PositiveInt = Annotated[int, Field(ge=1)]
P = ParamSpec("P")
T = TypeVar("T")


class StoryGraphArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    person_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    start_chapter: PositiveInt = 1
    end_chapter: PositiveInt | None = None
    hops: int = Field(default=1, ge=0, le=3)

    @model_validator(mode="after")
    def check_range(self):
        if self.end_chapter is not None and self.end_chapter < self.start_chapter:
            raise ValueError("end_chapter must be at or after start_chapter")
        return self


class ChapterExcerptArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    chapter: PositiveInt
    start_paragraph: PositiveInt = 1
    end_paragraph: PositiveInt | None = None
    max_chars: int = Field(default=2000, ge=1, le=8000)

    @model_validator(mode="after")
    def check_range(self):
        if self.end_paragraph is not None and self.end_paragraph < self.start_paragraph:
            raise ValueError("end_paragraph must be at or after start_paragraph")
        return self


class HistoricalSearchArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
    before_chapter: PositiveInt
    limit: int = Field(default=5, ge=1, le=5)


class MechanicalGuardsArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    chapters: list[PositiveInt] = Field(min_length=1)


class _ToolBudget:
    def __init__(self, limit: int):
        if type(limit) is not int or limit < 0:
            raise ValueError("max_tool_calls must be a nonnegative integer")
        self.limit = limit
        self.used = 0
        self.lock = Lock()

    def wrap(self, func: Callable[P, T]) -> Callable[P, T | dict]:
        @wraps(func)
        def limited(*args: P.args, **kwargs: P.kwargs):
            with self.lock:
                if self.used == self.limit:
                    return {
                        "ok": False,
                        "error": "tool_call_limit",
                        "stop_tool_calls": True,
                        "max_tool_calls": self.limit,
                        "tool_calls_used": self.used,
                        "message": "本次审稿的工具次数已用完，请依据已取得的资料结束工具调用。",
                    }
                self.used += 1
            return func(*args, **kwargs)

        return limited


def _graph_for_person(graph: dict, person_name: str, first: int, last: int, hops: int) -> dict:
    current = view(graph, before_chapter=last + 1)
    frontier = {node["id"] for node in current["entities"]
                if node["kind"] == "person" and person_name in (node["name"], node["id"])}
    found_person = bool(frontier)
    visible = set(frontier)
    for _ in range(hops):
        nearby = {node for row in current["relations"]
                  if row["source"] in frontier or row["target"] in frontier
                  for node in (row["source"], row["target"])}
        frontier = nearby - visible
        if not frontier:
            break
        visible.update(frontier)

    def relevant_state(row):
        return row["entity_id"] in visible or row.get("value_id") in visible

    def relevant_relation(row):
        return row["source"] in visible or row["target"] in visible

    def in_range(row):
        return first <= row["chapter"] <= last

    all_states = [row for row in current["history"] if relevant_state(row) and in_range(row)]
    all_links = [row for row in graph["relation_history"] if relevant_relation(row) and in_range(row)]
    evidence_ids = {row["fact_id"] for row in all_states + all_links}
    evidence = [row for row in graph["events"] if in_range(row) and (
        row["fact_id"] in evidence_ids or (found_person and person_name in row["quote"])
    )]
    return {
        "ok": True,
        "person_name": person_name,
        "person_found": found_person,
        "revision": current["revision"],
        "start_chapter": first,
        "end_chapter": last,
        "entities": [node for node in current["entities"] if node["id"] in visible],
        "relations": [row for row in current["relations"] if row["source"] in visible and row["target"] in visible],
        "current_states": [row for row in current["current_states"] if relevant_state(row)],
        "history": all_states,
        "relation_history": all_links,
        "evidence": evidence,
        "note": current["note"],
    }


def _tool_result_summary(name, result):
    if name == "search_historical_chapters":
        return dict(ok=result["ok"], error=result.get("error"), mode=result["mode"],
                    retrieval_ms=result["elapsed_ms"],
                    chunk_ids=[row["chunk_id"] for row in result["hits"]],
                    sources=[dict(chapter=row["chapter"], paragraph=row["paragraph"],
                                  quote=row["content"][:160]) for row in result["hits"]])
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error")}
    if name == "get_chapter_excerpt":
        offset = result["start_offset"]
        return dict(ok=True, chapter=result["chapter"], truncated=result["truncated"],
                    characters=len(result["excerpt"]), sources=[
            dict(chapter=result["chapter"], paragraph=row["paragraph"],
                 quote=result["excerpt"][row["start"] - offset:row["visible_end"] - offset][:160])
            for row in result["anchors"][:8]
        ])
    if name == "query_story_graph":
        return dict(ok=True, person_found=result["person_found"], entities=len(result["entities"]),
                    states=len(result["current_states"]), relations=len(result["relations"]), sources=[
            dict(chapter=row["chapter"], paragraph=row["paragraph"], quote=row["quote"][:160])
            for row in result["evidence"][:8]
        ])
    return dict(ok=True, findings_count=len(result["findings"]))


def create_review_tools(
    store: Store, book_id: str, *, max_tool_calls: int = 3, author_instruction: str = "",
    expected_revision: str | None = None, trace_job_id: str | None = None,
    chapter_retriever=None, history_before: int | None = None,
) -> list[BaseTool]:
    """Bind V2 read-only tools to the current candidate or accepted revision."""
    budget = _ToolBudget(max_tool_calls)
    with store.read() as db:
        db.execute("BEGIN")
        book = store.get("books", book_id, db)
        revision_id = book["candidate"] or book["accepted"]
        if revision_id is None:
            raise ValueError("the book has no manuscript revision to review")
        if expected_revision is not None and revision_id != expected_revision:
            raise ValueError("the review manuscript revision has changed")
        revision = store.get("revisions", revision_id, db)
        if trace_job_id is not None and store.get("jobs", trace_job_id, db)["book_id"] != book_id:
            raise ValueError("the trace job must belong to the tool manuscript")
        plan = book.get("plan") or {}
        cached = (db.execute("SELECT data FROM story_graphs WHERE id=?",
                             (projection_key(revision, plan, book["brief"]),)).fetchone()
                  if "hash" in revision and "facts" in revision else None)
    chapters_by_number = {chapter["number"]: chapter for chapter in revision["chapters"]}
    last_chapter = max(chapters_by_number, default=0)
    # StoryGraphRepository.query populates a persistent cache on a miss. Use
    # the same pure projection with this run's local snapshot instead.
    graph = json.loads(cached[0]) if cached else project(revision, plan, book["brief"])
    instruction = "\n".join(filter(None, (book["brief"].get("constraints", ""), author_instruction)))

    def instrument(func):
        limited = budget.wrap(func)
        if trace_job_id is None:
            return limited
        parameters = signature(func)

        @wraps(func)
        def traced(*args, **kwargs):
            binding = parameters.bind(*args, **kwargs)
            binding.apply_defaults()
            name = func.__name__
            with trace_span(store, trace_job_id, "review", "continuity_critic", "tool",
                            tool_name=name, arguments=dict(binding.arguments)) as span:
                result = limited(*args, **kwargs)
                span["result"] = _tool_result_summary(name, result)
                if not result.get("ok"):
                    span["outcome"] = "blocked"
                return result
        return traced

    @tool(args_schema=StoryGraphArgs)
    @instrument
    def query_story_graph(person_name: str, start_chapter: int = 1,
                          end_chapter: int | None = None, hops: int = 1) -> dict:
        """查询人物在截止章的关系和状态。历史与证据限制在所选章节范围内。"""
        last = last_chapter if end_chapter is None else end_chapter
        if not start_chapter <= last <= last_chapter:
            raise ValueError("chapter range is outside this revision")
        return deepcopy(_graph_for_person(graph, person_name, start_chapter, last, hops))

    @tool(args_schema=ChapterExcerptArgs)
    @instrument
    def get_chapter_excerpt(chapter: int, start_paragraph: int = 1,
                            end_paragraph: int | None = None, max_chars: int = 2000) -> dict:
        """按非空段落编号读取原文。锚点使用章内从零开始、左闭右开的字符偏移。"""
        if chapter not in chapters_by_number:
            raise ValueError(f"chapter {chapter} is absent from this revision")
        text = chapters_by_number[chapter]["text"]
        spans = paragraph_offsets(text)
        last = len(spans) if end_paragraph is None else end_paragraph
        if not start_paragraph <= last <= len(spans):
            raise ValueError("paragraph range is outside this chapter")
        start, end = spans[start_paragraph - 1][0], spans[last - 1][1]
        excerpt_end = min(end, start + max_chars)
        return {
            "ok": True,
            "revision": revision_id,
            "chapter": chapter,
            "source_hash": digest(text),
            "excerpt": text[start:excerpt_end],
            "start_offset": start,
            "end_offset": excerpt_end,
            "truncated": excerpt_end < end,
            "anchors": [
                {"paragraph": number, "start": left, "end": right,
                 "visible_end": min(right, excerpt_end)}
                for number, (left, right) in enumerate(spans[start_paragraph - 1:last], start_paragraph)
                if left < excerpt_end
            ],
        }

    @tool(args_schema=MechanicalGuardsArgs)
    @instrument
    def run_mechanical_guards(chapters: list[int]) -> dict:
        """定位指定章节的相邻重复和离场顺序异常，保留跨章离场证据。"""
        requested = set(chapters)
        if missing := requested - chapters_by_number.keys():
            raise ValueError(f"chapters absent from this revision: {sorted(missing)}")
        checks = [
            {"kind": "adjacent_copy", "chapter": number, **row}
            for number in sorted(requested)
            for row in adjacent_copies(chapters_by_number[number]["text"], instruction)
        ]
        source = [chapters_by_number[n] for n in sorted(chapters_by_number) if n <= max(requested)]
        checks.extend(row for row in departure_conflicts(source) if row["chapter"] in requested)
        checks.sort(key=lambda row: (row["chapter"], row["paragraph"], row["kind"]))
        return {"ok": True, "revision": revision_id, "chapters": sorted(requested), "findings": checks}

    tools = [query_story_graph, get_chapter_excerpt, run_mechanical_guards]
    if chapter_retriever is not None and last_chapter > 1:
        @tool(args_schema=HistoricalSearchArgs)
        @instrument
        def search_historical_chapters(query: str, before_chapter: int, limit: int = 5) -> dict:
            """按人名、物品或情节搜索指定章之前的原文。填写正在核查的章节号，结果附原文章段。"""
            if before_chapter > min(history_before or last_chapter, last_chapter):
                raise ValueError("chapter range is outside this review's history")
            result = chapter_retriever.search_for_job(trace_job_id, book, revision, [query],
                                                     before_chapter=before_chapter, limit=limit)
            return {**result, "ok": bool(result["hits"]), "error": None if result["hits"] else "no_matching_passages"}

        tools.append(search_historical_chapters)
    return tools
