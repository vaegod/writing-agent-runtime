from concurrent.futures import ThreadPoolExecutor

from pydantic import ValidationError
import pytest

from agent_runtime.v2.primitives import digest
from agent_runtime.v2.review_tools import create_review_tools
from test_v2_runtime import setup


FIRST = (
    "  林晚把铜钥匙收好，站在门厅。  \r\n\r\n"
    "我拉开了沉重的铁门。我拉开了沉重的铁门。\r\n"
    "我上了车。车辆随后驶离。"
)
SECOND = "我走向车门。\n林晚想起从前曾把铜钥匙交给许宁。"


@pytest.fixture
def manuscript(setup):
    store, _ = setup
    brief = {"premise": "交接", "pov": "第一人称", "narrator_name": "林晚", "chapter_count": 2}
    book = store.create_book("测试", brief)
    chapters = [{"number": number, "text": text, "complete": True}
                for number, text in enumerate([FIRST, SECOND], 1)]
    with store.tx() as db:
        book = store.get("books", book["id"], db)
        book["plan"] = {"characters": [{"name": "林晚"}, {"name": "许宁"}]}
        facts = [
            dict(id="current", chapter=1, paragraph=1, quote="林晚把铜钥匙收好，站在门厅。",
                 source_hash=digest(FIRST), status="author_confirmed",
                 event_mode="occurrence", temporal_scope="current",
                 relations=[dict(subject="林晚", predicate="holds", object="铜钥匙")],
                 state_changes=[dict(entity="林晚", attribute="location", value="门厅",
                                     entity_kind="person", value_kind="place",
                                     operation="set", temporal_scope="current")]),
            dict(id="past", chapter=2, paragraph=2, quote="林晚想起从前曾把铜钥匙交给许宁。",
                 source_hash=digest(SECOND), status="pending",
                 event_mode="occurrence", temporal_scope="past", learned_via="remembered",
                 relations=[dict(subject="许宁", predicate="holds", object="铜钥匙")]),
        ]
        revision = store.revision(db, book, chapters, facts=facts, source="test", complete=True)
    return store, book["id"], revision["id"]


def tools_for(manuscript, **options):
    store, book_id, _ = manuscript
    return {tool.name: tool for tool in create_review_tools(store, book_id, **options)}


def test_story_graph_keeps_current_state_and_historical_evidence_separate(manuscript):
    tool = tools_for(manuscript)["query_story_graph"]
    result = tool.invoke({"person_name": " 林晚 ", "start_chapter": 2, "end_chapter": 2})
    assert result["person_found"] and result["revision"] == manuscript[2]
    assert {row["value"] for row in result["current_states"]} >= {"林晚", "门厅"}
    assert any(row["predicate"] == "holds" and row["chapter"] == 1 for row in result["relations"])
    evidence, = result["evidence"]
    assert (evidence["fact_id"], evidence["temporal_scope"], evidence["learned_via"]) == (
        "past", "past", "remembered",
    )
    assert not result["relation_history"][0]["current_eligible"]
    before = tool.invoke({"person_name": "林晚", "end_chapter": 1})
    assert all(row["chapter"] == 1 for row in before["evidence"])


def test_excerpt_uses_exact_original_offsets_and_a_hard_character_cap(manuscript):
    tool = tools_for(manuscript)["get_chapter_excerpt"]
    result = tool.invoke({"chapter": 1, "start_paragraph": 1, "end_paragraph": 2, "max_chars": 5})
    assert result["truncated"] and result["excerpt"] == "林晚把铜钥"
    assert len(result["excerpt"]) == 5 and result["start_offset"] == 2
    assert result["excerpt"] == FIRST[result["start_offset"]:result["end_offset"]]
    anchor, = result["anchors"]
    assert anchor == {"paragraph": 1, "start": 2, "end": FIRST.index("。") + 1, "visible_end": 7}
    full = tool.invoke({"chapter": 1, "start_paragraph": 1, "end_paragraph": 2})
    assert "\r\n\r\n" in full["excerpt"] and not full["truncated"]
    assert full["source_hash"] == digest(FIRST)
    assert [anchor["paragraph"] for anchor in full["anchors"]] == [1, 2]


def test_guards_return_precise_repeat_and_cross_chapter_departure_evidence(manuscript):
    tool = tools_for(manuscript)["run_mechanical_guards"]
    repeat, departure = tool.invoke({"chapters": [2, 1, 1]})["findings"]
    assert (repeat["kind"], repeat["chapter"], repeat["paragraph"]) == ("adjacent_copy", 1, 2)
    assert all(FIRST[row["start"]:row["end"]] == repeat["quote"] for row in repeat["occurrences"])
    assert (departure["kind"], departure["chapter"], departure["paragraph"]) == ("departure_order", 2, 1)
    assert departure["boarding"]["chapter"] == departure["departure"]["chapter"] == 1
    assert tool.invoke({"chapters": [2]})["findings"] == [departure]


@pytest.mark.parametrize(("name", "inputs"), [
    ("query_story_graph", {"person_name": " ", "end_chapter": 1}),
    ("query_story_graph", {"person_name": "林晚", "start_chapter": 2, "end_chapter": 1}),
    ("query_story_graph", {"person_name": "林晚", "hops": 4}),
    ("get_chapter_excerpt", {"chapter": "1"}),
    ("get_chapter_excerpt", {"chapter": 1, "max_chars": 8001}),
    ("get_chapter_excerpt", {"chapter": 1, "start_paragraph": 2, "end_paragraph": 1}),
    ("run_mechanical_guards", {"chapters": []}),
    ("run_mechanical_guards", {"chapters": [True]}),
    ("run_mechanical_guards", {"chapters": [1], "book_id": "other"}),
])
def test_tools_validate_arguments_before_execution(manuscript, name, inputs):
    with pytest.raises(ValidationError):
        tools_for(manuscript)[name].invoke(inputs)


def test_snapshot_and_tools_have_no_database_write_side_effects(manuscript, monkeypatch):
    store = manuscript[0]
    with store.read() as db:
        before = list(db.iterdump())

    def forbidden():
        pytest.fail("read-only tool attempted to open a V2 write transaction")

    monkeypatch.setattr(store, "tx", forbidden)
    entry = tools_for(manuscript)
    entry["query_story_graph"].invoke({"person_name": "林晚"})
    entry["get_chapter_excerpt"].invoke({"chapter": 1})
    entry["run_mechanical_guards"].invoke({"chapters": [1, 2]})
    with store.read() as db:
        assert list(db.iterdump()) == before
        assert db.execute("SELECT COUNT(*) FROM story_graphs").fetchone() == (0,)


def test_tool_budget_is_shared_and_reset_only_by_a_fresh_run(manuscript):
    entry = tools_for(manuscript)
    assert entry["query_story_graph"].invoke({"person_name": "林晚"})["ok"]
    assert entry["get_chapter_excerpt"].invoke({"chapter": 1})["ok"]
    assert entry["run_mechanical_guards"].invoke({"chapters": [1]})["ok"]
    limited = entry["get_chapter_excerpt"].invoke({"chapter": 99})
    assert not limited["ok"] and limited["stop_tool_calls"] is True
    assert limited["error"] == "tool_call_limit" and limited["tool_calls_used"] == 3
    assert entry["run_mechanical_guards"].invoke({"chapters": [2]}) == limited
    assert tools_for(manuscript)["get_chapter_excerpt"].invoke({"chapter": 1})["ok"]


def test_tool_budget_claim_is_atomic_for_parallel_calls(manuscript):
    tool = tools_for(manuscript, max_tool_calls=2)["get_chapter_excerpt"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(tool.invoke, [{"chapter": 1}] * 8))
    assert sum(result["ok"] for result in results) == 2
    assert all(result.get("stop_tool_calls") for result in results if not result["ok"])
