import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from agent_runtime.v2 import api as api_module
from agent_runtime.v2.api import create_app
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.store import Store
from agent_runtime.v2.worker import tick
from test_v2_review_committee import ROLES, continuity_reply, finding, prepared, reply
from test_v2_runtime import new_job, response, setup


def test_trace_auto_migration_and_concurrent_writers_share_ordered_sse_ids(setup):
    store, settings = setup
    _, _, job = new_job(store, settings)
    job_id = job["id"]
    # A fixture with the previous database shape must retain its original SSE cursor.
    prior_id = store.events(job_id)[-1]["id"]
    with store.tx() as db:
        db.execute("DROP TABLE job_trace_events")
    writers = [Store(store.root), Store(store.root), Store(store.root)]
    barrier = Barrier(len(writers))

    def record(index):
        writer = writers[index]
        barrier.wait(timeout=8)
        for turn in range(12):
            writer.trace_event(job_id, "review", f"critic_{index}", "progress", payload={"turn": turn})

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(record, range(3)))

    trace = store.job_trace(job_id)
    ids = [row["event_id"] for row in trace["events"]]
    assert len(ids) == 36 and ids == sorted(set(ids)) and min(ids) > prior_id
    stream, status, _, _ = store.stream_batch(job_id, after=prior_id)
    assert [row["id"] for row in stream] == ids
    assert all(row["id"] == row["event_id"] and "turn" in row["payload"] for row in stream)
    assert status == "queued"


def test_trace_endpoint_describes_actual_parallel_committee_arbitration_and_usage(setup):
    barrier = Barrier(3)

    def transport(profile, messages, output, json_mode, task):
        if task in ROLES:
            barrier.wait(timeout=8)
        if task == "continuity_critic":
            return continuity_reply()
        if task == "editorial_critic":
            return reply([finding(task, quote="这里是一段正文中不存在的完整引用。", anchor=9)])
        if task == "compliance_critic":
            return reply()
        assert task == "pov_review"
        return response('{"issues":[],"chapter_checks":[]}')

    gateway, job, _, _ = prepared(setup, transport, kind="review")
    with SqliteSaver.from_conn_string(":memory:") as saver:
        engine = Engine(gateway.store, gateway, saver)
        assert tick(gateway.store, engine)
        assert tick(gateway.store, engine)

    endpoint = f"/api/v2/jobs/{job['id']}/trace"
    client = TestClient(create_app(gateway.store.root))
    result = client.get(endpoint)
    assert result.status_code == 200
    trace = result.json()
    assert (trace["job_id"], trace["status"], trace["clock"]) == (job["id"], "completed", "unix_seconds")
    assert trace["parallel"]["max_concurrency"] == 3 and trace["parallel"]["overlap_ms"] > 0
    assert trace["parallel"]["sum_duration_ms"] > trace["parallel"]["occupied_ms"]
    assert {s["actor"] for s in trace["spans"] if s["kind"] == "critic"} == set(ROLES)
    assert len([s for s in trace["spans"] if s["kind"] == "model"]) == trace["usage"]["requests"] == 4
    assert trace["usage"]["total_tokens"] == 400 and trace["usage"]["usage_priced_rmb"] > 0
    assert trace["budget"]["calls"] == 4 and trace["budget"]["tokens"] == 400
    assert trace["arbitration"]["dropped_unanchored_count"] == 1
    assert trace["arbitration"]["conflict_resolution_count"] == 0 and trace["tool_calls"] == []
    assert {"stage_changed", "budget_changed", "job_finished"} <= {r["event_type"] for r in trace["events"]}
    assert all(s["duration_ms"] >= 0 and s["ended_at"] >= s["started_at"] for s in trace["spans"])
    assert client.get("/api/v2/jobs/unknown/trace").status_code == 404


def test_author_interrupt_records_actual_graph_wait_and_closed_stream(setup):
    store, settings = setup
    gateway, _, job = new_job(store, settings, count=1)
    with SqliteSaver.from_conn_string(":memory:") as saver:
        engine = Engine(store, gateway, saver)
        assert tick(store, engine)
        assert tick(store, engine)
    trace = store.job_trace(job["id"])
    assert trace["status"] == "waiting_author"
    assert any(row["event_type"] == "interrupt_waiting" for row in trace["events"])
    assert any(row["kind"] == "stage" and row["stage"] == "approve"
               and row["outcome"] == "waiting_author" for row in trace["spans"])
    response = TestClient(create_app(store.root)).get(f"/api/v2/jobs/{job['id']}/events")
    assert response.status_code == 200 and '"kind":"stream_closed","status":"waiting_author"' in response.text


def test_events_resume_heartbeat_increment_and_drain_late_span_after_terminal(setup, monkeypatch):
    store, settings = setup
    _, _, job = new_job(store, settings)
    job_id = job["id"]
    path = f"/api/v2/jobs/{job_id}/events"
    created = store.events(job_id)[-1]["id"]
    with store.tx() as db:
        store.event(db, job_id, "legacy_event")
    last_seen = store.events(job_id)[-1]["id"]
    app = create_app(store.root)
    monkeypatch.setattr(api_module, "_EVENT_POLL_SECONDS", 0.005)
    monkeypatch.setattr(api_module, "_EVENT_HEARTBEAT_SECONDS", 0.0)
    chunks, headers = [], {}
    did_start = did_finish = did_close_span = False

    async def receive():
        # No client disconnect in this test; the application must close the stream itself.
        await asyncio.Event().wait()

    async def send(message):
        nonlocal did_start, did_finish, did_close_span
        if message["type"] == "http.response.start":
            headers.update(dict(message["headers"]))
        if message["type"] != "http.response.body" or not message.get("body"):
            return
        text = message["body"].decode("utf-8")
        chunks.append(text)
        if text == ": heartbeat\n\n" and not did_start:
            did_start = True
            await asyncio.to_thread(store.trace_event, job_id, "review", "continuity_critic", "critic_started",
                                    started_at=10.0, span_id="late-critic")
        if '"event_type":"critic_started"' in text and not did_finish:
            did_finish = True
            await asyncio.to_thread(store.update_job, job_id, status="completed", stage="finish")
        if '"event_type":"job_finished"' in text and not did_close_span:
            did_close_span = True
            await asyncio.to_thread(store.trace_event, job_id, "review", "continuity_critic", "critic_finished",
                                    started_at=10.0, ended_at=11.0, duration_ms=1000.0, span_id="late-critic")

    async def consume():
        await asyncio.wait_for(app({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "http", "path": path,
            "raw_path": path.encode(), "query_string": f"after_id={created}".encode(), "root_path": "",
            "headers": [(b"host", b"testserver"), (b"last-event-id", str(last_seen).encode())],
            "client": ("127.0.0.1", 1000), "server": ("testserver", 80),
        }, receive, send), timeout=5)

    asyncio.run(consume())
    assert b"text/event-stream" in headers[b"content-type"]
    assert ": heartbeat\n\n" in chunks
    assert did_start and did_finish and did_close_span
    assert "legacy_event" not in "".join(chunks)
    types = [json.loads(line[6:]).get("kind") for chunk in chunks for line in chunk.splitlines()
             if line.startswith("data: ")]
    assert types.index("critic_started") < types.index("job_finished") < types.index("critic_finished") < types.index("stream_closed")
    ids = [int(line[4:]) for chunk in chunks for line in chunk.splitlines() if line.startswith("id: ")]
    assert ids == sorted(set(ids)) and ids[0] > last_seen
    client = TestClient(app)
    assert client.get(path, headers={"Last-Event-ID": str(ids[-1])}).status_code == 204
    assert client.get(path, headers={"Last-Event-ID": "invalid"}).status_code == 422
