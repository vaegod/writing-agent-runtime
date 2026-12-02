"""Independent specialist reviews with evidence-bound, deterministic arbitration."""

from __future__ import annotations

from functools import partial
from itertools import combinations
import json
from operator import add
from time import perf_counter
from typing import Annotated, Literal, TypedDict

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from pydantic import BaseModel, ConfigDict, Field

from .control import length_report
from .langchain_adapter import V2GatewayChatModel, _object
from .primitives import Conflict, digest, encode
from .review_tools import create_review_tools
from .runtime_helpers import paragraphs


CriticRole = Literal["continuity_critic", "editorial_critic", "compliance_critic"]
Category = Literal["continuity", "pov", "repetition", "departure", "foreshadowing",
                   "pacing", "language", "policy", "format", "length"]
Action = Literal["delete", "preserve", "revise", "manual_review"]
ROLES: tuple[CriticRole, ...] = ("continuity_critic", "editorial_critic", "compliance_critic")
PRIORITY = {role: index for index, role in enumerate(("compliance_critic", "continuity_critic", "editorial_critic"))}
SEVERITY = {"critical": 0, "high": 1, "medium": 2, "low": 3}
TOOL_LIMIT = 3
CATEGORIES = {
    "continuity_critic": {"continuity", "pov", "repetition", "departure", "foreshadowing"},
    "editorial_critic": {"pacing", "language"},
    "compliance_critic": {"policy", "format", "length", "repetition", "departure"},
}


class ParagraphRange(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    start: int
    end: int


class EvidenceRef(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    chapter: int
    paragraph_anchor: int | ParagraphRange
    quote: str = Field(max_length=2000)


class CommitteeFinding(EvidenceRef):
    critic_role: CriticRole
    category: Category
    severity: Literal["low", "medium", "high", "critical"]
    issue_summary: str = Field(min_length=1, max_length=1000)
    evidence_refs: list[EvidenceRef] = Field(max_length=8)
    suggested_action: Action
    action_detail: str = Field(default="", max_length=600)


class _CriticReply(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    findings: list[CommitteeFinding] = Field(max_length=12)


class CriticStats(TypedDict):
    critic_role: CriticRole
    elapsed_ms: float
    findings_count: int
    tool_calls: int
    tool_limit_reached: bool
    ledger_calls: int
    usage_calls: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    error: str | None


class CommitteeState(TypedDict, total=False):
    findings: Annotated[list[CommitteeFinding], add]
    critic_stats: Annotated[list[CriticStats], add]
    review: dict


class CriticInput(TypedDict):
    critic_role: CriticRole


def dispatch_critics(state: CommitteeState) -> list[Send]:
    return [Send(role, {"critic_role": role}) for role in ROLES]


def _span(ref: EvidenceRef) -> tuple[int, int]:
    anchor = ref.paragraph_anchor
    return (anchor, anchor) if isinstance(anchor, int) else (anchor.start, anchor.end)


def _located(ref: EvidenceRef, sources: dict[int, list[str]]) -> bool:
    start, end = _span(ref)
    chapter = sources.get(ref.chapter, [])
    if not 1 <= start <= end <= len(chapter) or not ref.quote.strip():
        return False
    quoted = ref.quote.split("\n")
    if len(quoted) != end - start + 1:
        return False
    if start == end:
        return ref.quote in chapter[start - 1]
    return (chapter[start - 1].endswith(quoted[0]) and chapter[end - 1].startswith(quoted[-1])
            and quoted[1:-1] == chapter[start:end - 1] and bool(quoted[0] and quoted[-1]))


def _overlaps(first: EvidenceRef, second: EvidenceRef) -> bool:
    left, right = _span(first)
    start, end = _span(second)
    return first.chapter == second.chapter and left <= end and start <= right


def _identity(finding: CommitteeFinding) -> str:
    return digest(finding.model_dump(mode="json"))


def _clashes(first: CommitteeFinding, second: CommitteeFinding) -> bool:
    return (first.critic_role != second.critic_role and _overlaps(first, second)
            and max(SEVERITY[first.severity], SEVERITY[second.severity]) <= SEVERITY["high"]
            and "delete" in {first.suggested_action, second.suggested_action}
            and first.suggested_action != second.suggested_action)


def _clusters(findings: list[CommitteeFinding]) -> list[list[CommitteeFinding]]:
    clusters = []
    for finding in sorted(findings, key=lambda row: (row.chapter, *_span(row))):
        if clusters and any(_overlaps(finding, other) for other in clusters[-1]):
            clusters[-1].append(finding)
        else:
            clusters.append([finding])
    return clusters


def _as_issue(winner: CommitteeFinding, sources: dict[int, list[str]]) -> tuple[dict, int]:
    labels = {
        "pov": ("视角", "pov_leak"),
        "continuity": ("因果", "contradiction"),
        "departure": ("因果", "contradiction"),
        "repetition": ("重复", "replayed_event"),
        "foreshadowing": ("因果", "uncertain"),
        "policy": ("合规", "uncertain"),
        "format": ("格式", "uncertain"),
        "length": ("篇幅", "uncertain"),
        "pacing": ("语言", "preference"),
        "language": ("语言", "preference"),
    }
    suggestions = {
        "delete": "核对该段功能后仅处理已定位的问题，保留必要信息及上下文。",
        "preserve": "保留本段承载的已定位证据。",
        "revise": "在原文证据范围内定向修正，保留核心事实和未涉及的内容。",
        "manual_review": "交作者核对并决定处理方式。",
    }
    refs, dropped = [], 0
    for ref in winner.evidence_refs:
        if not _located(ref, sources):
            dropped += 1
            continue
        if _overlaps(winner, ref):
            continue
        start, end = _span(ref)
        # V2 related evidence has one paragraph anchor and a literal quote.
        row = dict(chapter=ref.chapter, paragraph=start, paragraph_end=end, quote=ref.quote)
        if row not in refs:
            refs.append(row)
    category, defect = labels[winner.category]
    start, end = _span(winner)
    protected = winner.suggested_action in {"preserve", "manual_review"} or winner.category in {
        "foreshadowing", "policy", "format", "length", "pacing", "language",
    }
    if winner.suggested_action == "preserve":
        defect = "uncertain"
    clear = (not protected and SEVERITY[winner.severity] <= SEVERITY["high"]
             and (defect == "pov_leak" or bool(refs)))
    return (dict(target="body", chapter=winner.chapter, paragraph=start, paragraph_end=end,
                 quote=winner.quote, category=category, defect_type=defect, reason=winner.issue_summary,
                 suggestion=winner.action_detail.strip() or suggestions[winner.suggested_action],
                 certainty="clear" if clear else "uncertain", protected=protected, scope="paragraph",
                 related_evidence=refs, review_source=winner.critic_role,
                 committee_finding_id=_identity(winner), committee_severity=winner.severity,
                 committee_action=winner.suggested_action), dropped)


def arbiter_node(state: CommitteeState, *, revision: dict) -> dict:
    sources = {chapter["number"]: paragraphs(chapter["text"]) for chapter in revision["chapters"]}
    findings = state.get("findings", [])
    located = [finding for finding in findings if _located(finding, sources)]
    issues, conflicts, merged = [], [], []
    dropped_refs = 0
    for cluster in _clusters(located):
        unique = {_identity(finding): finding for finding in cluster}
        ordered = sorted(unique.values(), key=lambda item: (
            PRIORITY[item.critic_role], SEVERITY[item.severity], _identity(item),
        ))
        winner = ordered[0]
        issue, dropped = _as_issue(winner, sources)
        dropped_refs += dropped
        issues.append(issue)
        conflicted = set()
        for higher, lower in combinations(ordered, 2):
            if _clashes(higher, lower):
                conflicted.add(_identity(lower))
                conflicts.append(dict(winner_id=_identity(higher), winner_role=higher.critic_role,
                                      winner_action=higher.suggested_action, disposition="conflict_note",
                                      finding=lower.model_dump(mode="json")))
        for finding in ordered[1:]:
            identity = _identity(finding)
            if identity not in conflicted:
                merged.append(dict(winner_id=_identity(winner), finding=finding.model_dump(mode="json")))
    roles = {row["critic_role"]: row for row in sorted(state.get("critic_stats", []),
                                                      key=lambda row: PRIORITY[row["critic_role"]])}
    metadata = dict(
        revision=revision["id"], roles=roles,
        complete=set(roles) == set(ROLES) and all(row["error"] is None for row in roles.values()),
        dropped_unanchored_count=len(findings) - len(located),
        dropped_unanchored_evidence_count=dropped_refs,
        conflict_resolution_count=len(conflicts), conflict_resolutions=conflicts, merged_findings=merged,
        tool_calls=sum(row["tool_calls"] for row in roles.values()),
    )
    # Keep coverage and verification empty until the existing V2 checks supply
    # their own evidence. An absence of findings never establishes coverage.
    return {"review": dict(issues=issues, chapter_checks=[], dependency_checks=[],
                           verifications=[], committee=metadata)}


def _ledger_usage(store, job_id, operations):
    with store.read() as db:
        rows = [json.loads(raw) for (raw,) in db.execute("SELECT data FROM calls WHERE job_id=?", (job_id,))]
    prefix = f"{job_id}:"
    calls = [row for row in rows if row["id"][len(prefix):].rsplit(":g", 1)[0] in operations]
    usages = [row.get("response", {}).get("usage") or {} for row in calls]
    fields = {"input_tokens": "prompt_tokens", "output_tokens": "completion_tokens", "total_tokens": "total_tokens"}
    reported = [usage for usage in usages if all(
        type(usage.get(field)) is int and usage[field] >= 0 for field in fields.values()
    )]
    return dict(ledger_calls=len(calls), usage_calls=len(reported),
                **{name: sum(row[field] for row in reported) if reported else None for name, field in fields.items()})


def _run_continuity(model, messages, tools, invoke, stats):
    ref = _CriticReply.model_json_schema()
    messages = [*messages, HumanMessage(content=(
        "只用已绑定的只读工具核对疑点，每次最多一个。可以直接结束核查。"
        "结束时 tool_calls 为空，content 为符合下列 schema 的 JSON 对象字符串。\n" + encode(ref)
    ))]
    bound = model.bind_tools(list(tools.values()), parallel_tool_calls=False)
    for index in range(TOOL_LIMIT):
        answer = invoke(bound, messages, f"tool-turn-{index}")
        if not answer.tool_calls:
            return _CriticReply.model_validate(_object(answer.content))
        call, = answer.tool_calls
        stats["tool_calls"] += 1
        try:
            result = tools[call["name"]].invoke(call["args"])
        except ValueError as exc:
            result = {"ok": False, "error": str(exc)}
        messages.extend([answer, ToolMessage(content=encode(result), tool_call_id=call["id"], name=call["name"])])
    stats["tool_limit_reached"] = True
    messages.append(HumanMessage(content="已达到三次工具调用上限。使用已有证据，直接返回审稿结果。"))
    return invoke(model.with_structured_output(_CriticReply), messages, "final")


def _run_critic(state: CriticInput, *, gateway, session, job, op, contexts, continuity_tools):
    role = state["critic_role"]
    started = perf_counter()
    operations = set()
    model = V2GatewayChatModel(gateway=gateway, job_id=job["id"], task=role, review_session=session)
    stats = dict(critic_role=role, tool_calls=0, tool_limit_reached=False, error=None)

    def invoke(runnable, messages, turn):
        logical_id = f"{op}:{role}:{turn}"
        operations.add(model.operation_key(logical_id))
        return runnable.invoke(messages, operation_id=logical_id)

    findings = []
    try:
        messages = contexts[role]
        if role == "continuity_critic":
            result = _run_continuity(model, messages, continuity_tools, invoke, stats)
        else:
            result = invoke(model.with_structured_output(_CriticReply), messages, "final")
        if any(row.critic_role != role or row.category not in CATEGORIES[role] for row in result.findings):
            raise OutputParserException("审稿角色返回了超出本角色范围的问题")
        findings = result.findings
    except Conflict as exc:
        stats["error"] = str(exc)
    except (OutputParserException, ValueError, TypeError, RecursionError):
        stats["error"] = "审稿角色的结构化输出无效"
    stats.update(findings_count=len(findings), elapsed_ms=round((perf_counter() - started) * 1000, 2),
                 **_ledger_usage(gateway.store, job["id"], operations))
    return {"findings": findings, "critic_stats": [stats]}


def run_review_committee(gateway, job, book, revision, op, anchored):
    options = dict(expected_revision=revision["id"], author_instruction=job["instruction"])
    tools = {tool.name: tool for tool in create_review_tools(gateway.store, book["id"], **options)}
    continuity_tools = {name: tools[name] for name in ("query_story_graph", "get_chapter_excerpt")}
    precheck = next(tool for tool in create_review_tools(gateway.store, book["id"], max_tool_calls=1, **options)
                    if tool.name == "run_mechanical_guards")
    inspection = precheck.invoke({"chapters": [row["chapter"] for row in anchored]})
    length = length_report(revision, book, job.get("chapter_scope"))
    instructions = {
        "continuity_critic": "只审连续性、时间线、叙述者知情范围、物品流转、离场和关键伏笔。"
                             "区分当前事件、回忆与说法。用精确章段与逐字原文，引用其他位置时同样注明章段。",
        "editorial_critic": "只审开篇钩子、冲突密度、拖沓、套话和具体表达。"
                            "节奏意见是编辑建议。用精确章段与逐字原文，不进行事实或合规判断。",
        "compliance_critic": "只审平台内容风险、本次硬字数约束、格式和机械缺陷。"
                              "预检线索不等于语义结论。用精确章段与逐字原文，区分配置限额和建议篇幅。",
    }
    specific = {
        "continuity_critic": dict(作品设定=book["brief"], 计划=book.get("plan")),
        "editorial_critic": dict(稿件标题=revision.get("title", ""), 稿件导语=revision.get("lead", "")),
        "compliance_critic": dict(机械预检=inspection, 篇幅检查=length, 硬字数上限={
            key: book["brief"].get(key) for key in ("max_total_chars", "chapter_min_chars", "chapter_max_chars")
        }),
    }
    contexts = {role: [
        SystemMessage(content=f"你的 critic_role 是 {role}。{instructions[role]} "
                              f"category 只能使用 {', '.join(sorted(CATEGORIES[role]))}。"),
        HumanMessage(content=encode(dict(版本=revision["id"], 作者要求=job["instruction"],
                                         正文=anchored, **specific[role]))),
    ] for role in ROLES}

    with gateway.parallel_review(job["id"]) as session:
        graph = StateGraph(CommitteeState)
        runner = partial(_run_critic, gateway=gateway, session=session, job=job, op=op,
                         contexts=contexts, continuity_tools=continuity_tools)
        for role in ROLES:
            graph.add_node(role, runner, input_schema=CriticInput)
        graph.add_node("arbiter", partial(arbiter_node, revision=revision))
        graph.add_conditional_edges(START, dispatch_critics, list(ROLES))
        graph.add_edge(list(ROLES), "arbiter")
        graph.add_edge("arbiter", END)
        final = graph.compile().invoke({"findings": [], "critic_stats": []}, config={"max_concurrency": 3})
    final["review"]["committee"]["mechanical_precheck_calls"] = 1
    return final["review"]
