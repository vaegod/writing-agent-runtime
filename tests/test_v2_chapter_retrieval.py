from dataclasses import replace

from langgraph.checkpoint.memory import InMemorySaver

from agent_runtime.config import load_settings
from agent_runtime.v2.chapter_retrieval import ChapterRetriever, chapter_passages
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.gateway import Gateway
from agent_runtime.v2.primitives import digest
from agent_runtime.v2.quality import evidence_span
from agent_runtime.v2.review_tools import create_review_tools
from agent_runtime.v2.store import Store


def embed(texts):
    """Deterministic vectors for wiring only."""
    return [[1, 0, 0] if any(word in text for word in ("封签", "铜牌", "通行凭据"))
             else [0, 1, 0] if "值守" in text else [0, 0, 1] for text in texts]


def seed(tmp_path):
    store = Store(tmp_path)
    book = store.create_book("跨章检索", dict(premise="原文证据", chapter_count=4, target_chars=2800))
    chapters = [dict(number=1, text="周岚去还钥匙。\n林覃将黄铜封签放进内袋。"),
                dict(number=2, text="许梨在北岸灯房值守。"),
                dict(number=3, text="当前章周岚拿出黄铜封签。"),
                dict(number=4, text="未来章节也写到了黄铜封签。")]
    with store.tx() as db:
        stored_book = store.get("books", book["id"], db)
        stored_book["plan"] = dict(characters=[{"name": "林覃"}, {"name": "周岚"}, {"name": "许梨"}],
                                   chapters=[dict(number=3, goal="周岚找黄铜封签", target_chars=1000)])
        revision = store.revision(db, stored_book, chapters, complete=True)
    return store, store.get("books", book["id"]), revision


def test_long_paragraph_split_has_overlap_and_exact_source():
    text = "短开头。\n\n" + "临江灯房曲折走道。" * 90 + "\n短结尾。"
    chunks = chapter_passages("book", dict(number=2, text=text))
    assert len(chunks) > 1
    assert any(first.end_offset - second.start_offset >= 50 for first, second in zip(chunks, chunks[1:]))
    for row in chunks:
        assert len(row.content) <= 500
        assert text[row.start_offset:row.end_offset] == row.content
        assert row.source_hash == digest(text)


def test_bm25_and_dense_routes_with_revision_cutoff(tmp_path):
    store, book, revision = seed(tmp_path)
    retriever = ChapterRetriever(store, embed=embed, model_key="test", batch_size=2)
    exact = retriever.search(book, revision, ["林覃 黄铜封签"], before_chapter=3, mode="bm25")
    semantic = retriever.search(book, revision, ["上次通行凭据交给了谁"], before_chapter=3, mode="vector")
    hybrid = retriever.search(book, revision, ["林覃 黄铜封签"], before_chapter=3)
    assert exact["hits"][0]["chapter"] == semantic["hits"][0]["chapter"] == hybrid["hits"][0]["chapter"] == 1
    assert hybrid["mode"] == "hybrid"
    assert all(row["chapter"] < 3 for row in hybrid["hits"])
    assert len({row["chunk_id"] for row in hybrid["hits"]}) == len(hybrid["hits"])
    assert ChapterRetriever(store).search(book, revision, ["黄铜封签"], before_chapter=3)["mode"] == "bm25_fallback"


def test_update_invalidates_changed_chapter_only_and_keeps_old_snapshot(tmp_path):
    store, book, old = seed(tmp_path)
    batches = []

    def recorded(texts):
        batches.append(list(texts))
        return embed(texts)

    retriever = ChapterRetriever(store, embed=recorded, model_key="test")
    retriever.search(book, old, ["黄铜封签"], before_chapter=3)
    with store.tx() as db:
        current_book = store.get("books", book["id"], db)
        chapters = [{**row, "text": "林覃把铜牌交给许梨。"} if row["number"] == 1 else row for row in old["chapters"]]
        revised = store.revision(db, current_book, chapters, complete=True)
    batches.clear()
    result = retriever.search(book, revised, ["铜牌"], before_chapter=3)
    assert batches == [["林覃把铜牌交给许梨。"], ["铜牌"]]
    assert all("封签" not in row["content"] for row in result["hits"])
    assert "封签" in retriever.search(book, old, ["封签"], before_chapter=3)["hits"][0]["content"]


def test_review_tool_references_verify_and_drafting_uses_same_history(tmp_path):
    store, book, revision = seed(tmp_path)
    settings = replace(load_settings(tmp_path), offline=True)
    gateway = Gateway(store, settings)
    gateway.chapter_retriever = ChapterRetriever(store, embed=embed, model_key="test")
    tools = {tool.name: tool for tool in create_review_tools(
        store, book["id"], expected_revision=revision["id"], chapter_retriever=gateway.chapter_retriever,
        history_before=3,
    )}
    result = tools["search_historical_chapters"].invoke(dict(query="林覃 黄铜封签", before_chapter=3))
    assert result["ok"] and result["revision"] == revision["id"]
    hit = result["hits"][0]
    excerpt = tools["get_chapter_excerpt"].invoke(dict(chapter=hit["chapter"], start_paragraph=2, end_paragraph=2))
    assert evidence_span(revision, hit["chapter"], excerpt["excerpt"], 2, 2) is not None
    assert "[Ch.1-P.1]" == hit["source"]

    job = store.create_job(book["id"], book["version"], "write", "", {}, "rag-test", {"chapter_rag": True, "profiles": {"writer": {"max_output": 8192}}})
    engine = Engine(store, gateway, InMemorySaver())
    context = engine.context({**job, "stage": "write"}, book, revision, 3)
    assert context["历史章节引证"][0]["chapter"] == 1
    assert "林覃将黄铜封签放进内袋。" in context["历史章节引证"][0]["content"]
    assert any(row["kind"] == "chapter_retrieval" for row in store.job_trace(job["id"])["spans"])
    gateway.chapter_retriever.embed = None
    assert engine.context({**job, "stage": "write"}, book, revision, 3)["历史章节引证"] == context["历史章节引证"]
    old_job = {**job, "stage": "write", "snapshot": {"profiles": job["snapshot"]["profiles"]}}
    assert "历史章节引证" not in engine.context(old_job, book, revision, 3)
