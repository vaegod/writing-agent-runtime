import asyncio
import json

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import BaseModel, Field
import pytest

from agent_runtime.v2.langchain_adapter import V2GatewayChatModel
from agent_runtime.v2.primitives import Conflict
from agent_runtime.v2.request_stream import RequestStopped
from agent_runtime.v2.review_tools import create_review_tools
from test_v2_runtime import new_job, response, setup


class Decision(BaseModel):
    chapter: int = Field(ge=1)
    passed: bool


class Review(BaseModel):
    decision: Decision


def make_model(setup, transport, **options):
    store, settings = setup
    gateway, _, job = new_job(store, settings, transport)
    return V2GatewayChatModel(gateway=gateway, job_id=job["id"], **options), store, job["id"]


def test_gateway_reserves_settles_and_replays_the_persisted_response(setup):
    calls = []
    store = setup[0]
    usage = {
        "prompt_tokens": 17, "completion_tokens": 6, "total_tokens": 23,
        "prompt_tokens_details": {"cached_tokens": 5},
        "completion_tokens_details": {"reasoning_tokens": 2},
    }

    def transport(profile, messages, output, json_mode, task):
        calls.append((messages, output, json_mode, task))
        pending, = store.all("calls")
        assert pending["status"] == "pending"
        assert pending["reserved_tokens"] > 23
        assert store.get("jobs", pending["job_id"])["budget"]["tokens"] == pending["reserved_tokens"]
        return {**response("已核对"), "usage": usage, "response_id": "provider-1"}

    llm, store, job_id = make_model(setup, transport, max_output=64)
    first = llm.invoke([SystemMessage(content="只做核对"), HumanMessage(content="看第一章", id="one")])
    second = asyncio.run(llm.ainvoke(
        [SystemMessage(content="只做核对"), HumanMessage(content="看第一章", id="two")]
    ))
    assert first.content == second.content == "已核对"
    assert first.usage_metadata == second.usage_metadata == {
        "input_tokens": 17, "output_tokens": 6, "total_tokens": 23,
        "input_token_details": {"cache_read": 5}, "output_token_details": {"reasoning": 2},
    }
    assert len(calls) == 1 and calls[0][1:] == (64, False, "review")
    row, = store.all("calls")
    assert row["status"] == "done" and row["response"]["usage"] == usage
    assert row["fingerprint"] and row["id"].startswith(f"{job_id}:lc:review:")
    assert first.response_metadata["response_id"] == "provider-1"
    assert store.get("jobs", job_id)["budget"]["tokens"] == 23


def test_explicit_operation_conflicts_when_reused_for_changed_input(setup):
    llm, store, _ = make_model(setup, lambda *args: response("已核对"), operation_id="review:round:1")
    llm.invoke("第一章")
    with pytest.raises(Conflict, match="请求内容发生变化"):
        llm.invoke("第二章")
    assert len(store.all("calls")) == 1


@pytest.mark.parametrize("cap", ["hard_calls", "hard_tokens"])
def test_budget_cap_stops_a_fresh_call_without_a_new_ledger_entry(setup, cap):
    calls = []
    llm, store, job_id = make_model(setup, lambda *args: calls.append(args) or response("正文"))
    llm.invoke("第一章")
    budget = store.get("jobs", job_id)["budget"]
    budget[cap] = budget["calls"] if cap == "hard_calls" else budget["tokens"]
    store.update_job(job_id, budget=budget)
    assert llm.invoke("第一章").content == "正文"
    with pytest.raises(Conflict, match="预算硬上限"):
        llm.invoke("第二章")
    assert len(calls) == len(store.all("calls")) == 1
    assert store.get("jobs", job_id)["budget"] == budget


def test_timeout_preserves_unknown_and_blocks_retries_without_authorization(setup):
    calls = []

    def timeout(*args):
        calls.append(args)
        raise RequestStopped("timeout test")

    llm, store, job_id = make_model(setup, timeout)
    with pytest.raises(Conflict, match="结果未知"):
        llm.invoke("审稿")
    with pytest.raises(Conflict, match="结果未知"):
        llm.invoke("再审一次")
    pending, = store.all("calls")
    assert pending["status"] == "unknown" and len(calls) == 1
    assert store.get("jobs", job_id)["budget"]["tokens"] == pending["reserved_tokens"]


def test_cancelled_response_is_saved_but_not_returned_to_the_agent(setup):
    store = setup[0]

    def transport(*args):
        row, = store.all("calls")
        store.update_job(row["job_id"], control="cancel")
        return response("已返回")

    llm, store, _ = make_model(setup, transport)
    with pytest.raises(Conflict, match="任务已停止"):
        llm.invoke("审稿")
    saved, = store.all("calls")
    assert saved["status"] == "done" and saved["response"]["text"] == "已返回"


def test_structured_output_validates_nested_pydantic_model_and_preserves_raw(setup):
    def transport(profile, messages, output, json_mode, task):
        assert json_mode
        contract = json.loads(messages[-1]["content"])["JSON_CONTRACT"]
        assert contract["properties"]["decision"]["$ref"] == "#/$defs/Decision"
        return response('{"decision":{"chapter":2,"passed":true}}')

    llm, store, _ = make_model(setup, transport)
    raw = llm.with_structured_output(Review, include_raw=True).invoke("审稿")
    assert raw["parsed"] == Review(decision=Decision(chapter=2, passed=True))
    assert isinstance(raw["raw"], AIMessage) and raw["raw"].usage_metadata["total_tokens"] == 100
    assert raw["parsing_error"] is None and len(store.all("calls")) == 1


@pytest.mark.parametrize(("text", "finish"), [
    ('{"decision":{"chapter":"2","passed":true}}', "stop"),
    ('{"decision":{"chapter":0,"passed":true}}', "stop"),
    ('{"decision":{"chapter":2,"passed":true,"extra":1}}', "stop"),
    ('{"decision":{"chapter":2,"chapter":1,"passed":true}}', "stop"),
    ('{"decision":{"chapter":2,"passed":true}}', "length"),
])
def test_structured_parse_failure_is_explicit_and_does_not_resend(setup, text, finish):
    llm, store, _ = make_model(setup, lambda *args: response(text, finish))
    structured = llm.with_structured_output(Review)
    with pytest.raises(OutputParserException):
        structured.invoke("审稿")
    raw = llm.with_structured_output(Review, include_raw=True).invoke("审稿")
    assert raw["parsed"] is None and isinstance(raw["parsing_error"], OutputParserException)
    saved, = store.all("calls")
    assert saved["status"] == "done" and saved["response"]["text"] == text


def test_json_schema_dict_enforces_nested_values(setup):
    schema = {
        "title": "Findings", "type": "object", "required": ["findings"], "additionalProperties": False,
        "properties": {"findings": {"type": "array", "minItems": 1, "items": {
            "type": "object", "required": ["chapter", "kind"], "additionalProperties": False,
            "properties": {"chapter": {"type": "integer", "minimum": 1}, "kind": {"enum": ["repeat"]}},
        }}},
    }
    llm, _, _ = make_model(setup, lambda *args: response('{"findings":[{"chapter":true,"kind":"repeat"}]}'))
    with pytest.raises(OutputParserException, match="chapter"):
        llm.with_structured_output(schema).invoke("审稿")


def test_json_schema_resolves_local_definitions_and_rejects_unsupported_assertions(setup):
    llm, store, _ = make_model(setup, lambda *args: response('{"decision":{"chapter":2,"passed":true}}'))
    assert llm.with_structured_output(Review.model_json_schema()).invoke("审稿") == {
        "decision": {"chapter": 2, "passed": True},
    }
    with pytest.raises(ValueError, match="unsupported JSON Schema keywords"):
        llm.with_structured_output({"title": "Unsupported", "type": "object", "not": {}})
    assert len(store.all("calls")) == 1


def test_bound_v2_tool_schema_preserves_cross_field_checks(setup):
    llm, store, _ = make_model(setup, lambda *args: response(
        '{"content":"","tool_calls":[{"name":"get_chapter_excerpt","args":'
        '{"chapter":1,"start_paragraph":3,"end_paragraph":2}}]}'
    ))
    book, = store.all("books")
    with store.tx() as db:
        store.revision(db, book, [{"number": 1, "text": "正文。", "complete": True}])
    tools = create_review_tools(store, book["id"])
    with pytest.raises(OutputParserException, match="end_paragraph"):
        llm.bind_tools(tools).invoke("审稿")


def test_bound_adapter_and_read_only_tools_run_in_the_same_langgraph(setup):
    def transport(profile, messages, output, json_mode, task):
        assert json_mode
        transcript = json.loads(messages[-1]["content"])["对话"]
        if transcript[-1]["role"] == "tool":
            assert json.loads(transcript[-1]["content"])["excerpt"] == "正文。"
            return response('{"content":"已查看","tool_calls":[]}')
        return response('{"content":"","tool_calls":'
                        '[{"name":"get_chapter_excerpt","args":{"chapter":1}}]}')

    llm, store, _ = make_model(setup, transport)
    book, = store.all("books")
    with store.tx() as db:
        store.revision(db, book, [{"number": 1, "text": "正文。", "complete": True}])
    tools = create_review_tools(store, book["id"], max_tool_calls=1)
    bound = llm.bind_tools(tools)
    assert [item["function"]["name"] for item in bound.kwargs["tools"]] == [tool.name for tool in tools]
    graph = StateGraph(MessagesState)
    graph.add_node("review", lambda state: {"messages": [bound.invoke(state["messages"])]})
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "review")
    graph.add_conditional_edges("review", tools_condition, {"tools": "tools", END: END})
    graph.add_edge("tools", "review")
    state = graph.compile().invoke({"messages": [HumanMessage(content="审稿")]})
    assert state["messages"][-1].content == "已查看"
    assert len(store.all("calls")) == 2


def test_tool_call_protocol_round_trips_ids_and_evidence_through_gateway(setup):
    def transport(profile, messages, output, json_mode, task):
        payload = json.loads(messages[-1]["content"])
        assert json_mode
        if payload["对话"][-1]["role"] == "tool":
            assert payload["对话"][-1]["tool_call_id"] == payload["对话"][-2]["tool_calls"][0]["id"]
            assert payload["对话"][-1]["content"] == "找到证据"
            return response('{"content":"审稿完成","tool_calls":[]}')
        return response('{"content":"","tool_calls":[{"name":"Decision","args":{"chapter":2,"passed":true}}]}')

    llm, store, _ = make_model(setup, transport)
    bound = llm.bind_tools([Decision], parallel_tool_calls=False)
    question = HumanMessage(content="审稿")
    call = bound.invoke([question])
    repeated = bound.invoke([question])
    tool_call, = call.tool_calls
    assert repeated.tool_calls == call.tool_calls
    assert tool_call["name"] == "Decision" and tool_call["args"] == {"chapter": 2, "passed": True}
    answer = bound.invoke([question, call, ToolMessage(content="找到证据", tool_call_id=tool_call["id"])])
    assert answer.content == "审稿完成" and answer.tool_calls == []
    assert len(store.all("calls")) == 2


@pytest.mark.parametrize(("reply", "message"), [
    ('{"content":"","tool_calls":[]}', "tool_choice"),
    ('{"content":"","tool_calls":[{"name":"Other","args":{}}]}', "tool_choice"),
    ('{"content":"","tool_calls":[{"name":"Decision","args":{"chapter":"2","passed":true}}]}', "chapter"),
])
def test_required_tool_does_not_accept_unbound_or_invalid_calls(setup, reply, message):
    llm, _, _ = make_model(setup, lambda *args: response(reply))
    bound = llm.bind_tools([Decision], tool_choice="Decision")
    with pytest.raises(OutputParserException, match=message):
        bound.invoke("审稿")
