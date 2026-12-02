import json
from threading import Barrier, Lock

from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Send
import pytest

from agent_runtime.config import load_settings
from agent_runtime.v2.api import create_app
from agent_runtime.v2.efficiency import basis, cached_chapter_checks, decision_key
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.primitives import encode
from agent_runtime.v2.prompting import COMMITTEE_SKILLS
from agent_runtime.v2.review_committee import (
    CommitteeFinding, ROLES, arbiter_node, dispatch_critics, run_review_committee,
)
from agent_runtime.v2.review_stopping import review_basis
from agent_runtime.v2.runtime_helpers import paragraphs
from agent_runtime.v2.worker import tick
from test_v2_bug_audit import seed_repair
from test_v2_departure_guard import APPROACH, CLEAN
from test_v2_runtime import new_job, response, setup


def finding(role, chapter=1, anchor=1, quote="我收好铜钥匙。", *, action="revise",
            category=None, severity="high", related=()):
    categories = dict(continuity_critic="pov", editorial_critic="pacing", compliance_critic="policy")
    return CommitteeFinding(
        critic_role=role, chapter=chapter, paragraph_anchor=anchor, quote=quote,
        category=category or categories[role], severity=severity, issue_summary="需要核对这处原文",
        evidence_refs=list(related), suggested_action=action,
    )


def reply(rows=()):
    return response(encode(dict(findings=[row.model_dump(mode="json") for row in rows])))


def continuity_reply(rows=()):
    return response(encode(dict(content=reply(rows)["text"], tool_calls=[])))


def prepared(setup, transport, text="我收好铜钥匙。\n我停在门口。", *, hard_calls=80, kind="revise"):
    store, settings = setup
    gateway, book, job = new_job(store, settings, transport, count=1)
    revision = seed_repair(store, book, job, text, [])
    budget = dict(job["budget"], hard_calls=hard_calls)
    store.update_job(job["id"], kind=kind, stage="review", round=0, repair_queue=[],
                     review_mode="committee", budget=budget)
    return gateway, store.get("jobs", job["id"]), store.get("books", book["id"]), revision


def run(gateway, job, book, revision, op="committee-test"):
    anchored = [dict(chapter=c["number"], paragraphs=[
        dict(id=n, text=text) for n, text in enumerate(paragraphs(c["text"]), 1)
    ]) for c in revision["chapters"]]
    return run_review_committee(gateway, job, book, revision, op, anchored)


def test_send_fanout_overlaps_three_transports_and_reduces_all_findings(setup):
    barrier = Barrier(3)
    seen = []
    writes = Lock()
    quotes = {
        "continuity_critic": "我收好铜钥匙。",
        "editorial_critic": "我停在门口。",
        "compliance_critic": "我抬手看表。",
    }

    def transport(profile, messages, output, json_mode, task):
        assert json_mode and task in ROLES
        with writes:
            seen.append(task)
        barrier.wait(timeout=8)
        row = finding(task, anchor=list(quotes).index(task) + 1, quote=quotes[task])
        return continuity_reply([row]) if task == "continuity_critic" else reply([row])

    gateway, job, book, revision = prepared(setup, transport, "\n".join(quotes.values()))
    sends = dispatch_critics({})
    assert all(isinstance(item, Send) for item in sends)
    assert {item.node for item in sends} == set(ROLES)
    result = run(gateway, job, book, revision)
    assert sorted(seen) == sorted(ROLES)
    assert [row["quote"] for row in result["issues"]] == list(quotes.values())
    assert result["committee"]["complete"]
    assert all(row["findings_count"] == 1 and row["total_tokens"] == 100
               for row in result["committee"]["roles"].values())


def test_skill_fragments_are_isolated_and_only_continuity_executes_three_tools(setup):
    inspections = {role: [] for role in ROLES}

    def transport(profile, messages, output, json_mode, task):
        prompt = messages[0]["content"]
        payload = json.loads(messages[1]["content"])
        inspections[task].append((prompt, payload))
        if task != "continuity_critic":
            assert "工具" not in payload
            return reply()
        if "工具" in payload:
            assert {tool["name"] for tool in payload["工具"]} == {"query_story_graph", "get_chapter_excerpt"}
            return response(encode(dict(content="", tool_calls=[
                dict(name="get_chapter_excerpt", args=dict(chapter=1, max_chars=15))
            ])))
        assert sum(message["role"] == "tool" for message in payload["对话"]) == 3
        assert "上限" in payload["对话"][-1]["content"]
        return reply()

    gateway, job, book, revision = prepared(setup, transport)
    report = run(gateway, job, book, revision)["committee"]
    assert report["complete"] and report["tool_calls"] == 3 and report["mechanical_precheck_calls"] == 1
    assert report["roles"]["continuity_critic"]["tool_limit_reached"]
    assert report["roles"]["continuity_critic"]["ledger_calls"] == 4
    assert report["roles"]["continuity_critic"]["total_tokens"] == 400
    for role, rows in inspections.items():
        allowed = {heading for sections in COMMITTEE_SKILLS[role].values() for heading in sections}
        denied = {heading for name, files in COMMITTEE_SKILLS.items() if name != role
                  for sections in files.values() for heading in sections} - allowed
        for prompt, payload in rows:
            for heading in allowed:
                assert heading in prompt
            for heading in denied:
                assert heading not in prompt
            assert "本机规则.md" not in prompt
            assert all(("机械预检" in message["content"]) == (role == "compliance_critic")
                       for message in payload["对话"] if message["role"] == "user" and "版本" in message["content"])
    assert len(inspections["editorial_critic"]) == len(inspections["compliance_critic"]) == 1


def test_strict_anchoring_filters_invalid_refs_without_falling_back_to_another_paragraph():
    rev = dict(id="r", chapters=[dict(number=1, text="我收好铜钥匙。\n我停在门口。")])
    rows = [
        finding("continuity_critic", chapter=2),
        finding("continuity_critic", anchor=9),
        finding("continuity_critic", anchor=2),  # Real quote, false location.
        finding("editorial_critic", anchor=1, quote="我收到了一把钥匙。"),
        finding("continuity_critic", related=[
            dict(chapter=1, paragraph_anchor=2, quote="不存在的证据"),
            dict(chapter=1, paragraph_anchor=1, quote="铜钥匙"),
            dict(chapter=1, paragraph_anchor=2, quote="我停在门口。"),
        ]),
    ]
    result = arbiter_node({"findings": rows}, revision=rev)["review"]
    assert result["committee"]["dropped_unanchored_count"] == 4
    assert result["committee"]["dropped_unanchored_evidence_count"] == 1
    issue, = result["issues"]
    assert issue["related_evidence"] == [
        dict(chapter=1, paragraph=2, paragraph_end=2, quote="我停在门口。"),
    ]


def test_arbiter_priority_resolves_conflicts_and_is_independent_of_completion_order():
    rev = dict(id="r", chapters=[dict(number=1, text="我收好铜钥匙。\n我停在门口。\n我抬手看表。")])
    preserve = finding("continuity_critic", anchor={"start": 1, "end": 2},
                       quote="我收好铜钥匙。\n我停在门口。", action="preserve", category="foreshadowing")
    editorial = finding("editorial_critic", action="delete", severity="critical")
    policy = finding("compliance_critic", anchor=2, quote="我停在门口。", action="delete")
    rows = [preserve, editorial, policy, editorial]
    result = arbiter_node({"findings": rows}, revision=rev)["review"]
    assert result == arbiter_node({"findings": list(reversed(rows))}, revision=rev)["review"]
    issue, = result["issues"]
    assert issue["review_source"] == "compliance_critic" and issue["protected"]
    assert [(note["winner_role"], note["finding"]["critic_role"])
            for note in result["committee"]["conflict_resolutions"]] == [
                ("compliance_critic", "continuity_critic"), ("continuity_critic", "editorial_critic"),
            ]
    lower = arbiter_node({"findings": rows[:2]}, revision=rev)["review"]
    assert lower["issues"][0]["review_source"] == "continuity_critic"
    assert lower["committee"]["conflict_resolutions"][0]["finding"]["critic_role"] == "editorial_critic"


def test_mode_isolated_in_requests_pov_decisions_and_automatic_stop_basis(setup, monkeypatch):
    gateway, committee, book, revision = prepared(setup, lambda *args: reply())
    store = gateway.store
    single = dict(committee, review_mode="single")
    old = {key: value for key, value in single.items() if key != "review_mode"}
    assert basis(old, book, revision, 1) == basis(single, book, revision, 1)
    assert basis(single, book, revision, 1) != basis(committee, book, revision, 1)
    assert review_basis(single, book, revision) != review_basis(committee, book, revision)
    issue = {"chapter": 1, "quote": "我收好铜钥匙。"}
    assert decision_key(single, book, revision, issue) != decision_key(committee, book, revision, issue)
    check = {"chapter": 1, "pov": "pass"}
    committee["review_reuse"] = single["review_reuse"] = {"pov": {
        "1": {"basis": basis(single, book, revision, 1), "check": check},
    }}
    assert cached_chapter_checks(single, book, revision) == [check]
    assert cached_chapter_checks(committee, book, revision) == []

    store.update_job(committee["id"], status="cancelled")
    def create(client, key, **options):
        return client.post(f"/api/v2/books/{book['id']}/jobs", json=dict(
            expected_version=store.get("books", book["id"])["version"], kind="review",
            idempotency_key=key, **options,
        ))
    monkeypatch.delenv("AGENT_REVIEW_MODE", raising=False)
    app = TestClient(create_app(store.root))
    default = create(app, "default-mode-001")
    assert default.status_code == 202 and default.json()["review_mode"] == "single"
    store.update_job(default.json()["id"], status="cancelled")
    explicit = create(app, "explicit-mode-001", review_mode="committee")
    assert explicit.status_code == 202 and explicit.json()["review_mode"] == "committee"
    assert create(app, "explicit-mode-001", review_mode="single").status_code == 409
    store.update_job(explicit.json()["id"], status="cancelled")
    monkeypatch.setenv("AGENT_REVIEW_MODE", "committee")
    assert load_settings(store.root).review_mode == "committee"
    configured = create(TestClient(create_app(store.root)), "config-mode-001")
    assert configured.status_code == 202 and configured.json()["review_mode"] == "committee"


def test_parallel_budget_reservations_are_atomic_and_no_sqlite_lock_error(setup):
    pause = Barrier(2)
    accepted = []
    store = setup[0]
    lock = Lock()

    def transport(profile, messages, output, json_mode, task):
        with lock:
            accepted.append(task)
        pause.wait(timeout=8)
        return continuity_reply() if task == "continuity_critic" else reply()

    gateway, job, book, revision = prepared(setup, transport, hard_calls=2)
    result = run(gateway, job, book, revision)["committee"]
    calls = store.all("calls")
    assert len(accepted) == len(calls) == 2
    assert {row["status"] for row in calls} == {"done"}
    persisted = store.get("jobs", job["id"])["budget"]
    assert persisted["calls"] == 2 and persisted["tokens"] == 200
    failures = [stats["error"] for stats in result["roles"].values() if stats["error"]]
    assert len(failures) == 1 and "预算硬上限" in failures[0]
    assert not result["complete"]


def test_unowned_pending_call_is_not_treated_as_live_committee_sibling(setup):
    def transport(*args):
        pytest.fail("unowned pending call must block provider usage")

    gateway, job, book, revision = prepared(setup, transport)
    stale = dict(id=job["id"] + ":old:g0:0", job_id=job["id"], status="pending")
    store = gateway.store
    with store.tx() as db:
        db.execute("INSERT INTO calls VALUES(?,?,?)", (stale["id"], job["id"], encode(stale)))
    result = run(gateway, job, book, revision)["committee"]
    assert not result["complete"] and all("结果未知" in row["error"] for row in result["roles"].values())
    assert store.all("calls") == [stale]


def test_committee_drives_v2_guard_and_stagnation_stop_end_to_end(setup):
    old = "他心里决定离开。"
    text = CLEAN + "\n" + old
    calls = []
    guard = Lock()

    def transport(profile, messages, output, json_mode, task):
        with guard:
            calls.append(task)
        if task == "continuity_critic":
            return continuity_reply([finding(task, anchor=3, quote=old)])
        if task in {"editorial_critic", "compliance_critic"}:
            return reply()
        if task == "pov_review":
            return response('{"issues":[],"chapter_checks":[]}')
        if task == "repair":
            return response(encode(dict(patches=[dict(before=old, after=APPROACH)])))
        pytest.fail(f"unexpected paid step: {task}")

    gateway, job, book, source = prepared(setup, transport, text)
    store = gateway.store
    with SqliteSaver.from_conn_string(":memory:") as saver:
        engine = Engine(store, gateway, saver)
        assert tick(store, engine)
        reviewed = store.get("jobs", job["id"])
        assert reviewed["stage"] == "repair", reviewed
        assert reviewed["quality_report"]["committee"]["complete"]
        eligible = [row for row in reviewed["issues"] if row["status"] == "confirmed"]
        assert any(row["review_source"] == "continuity_critic" and row["quote"] == old for row in eligible)
        assert tick(store, engine)
        saved = store.get("jobs", job["id"])
        assert "已驶离" in saved["failed_repairs"]["1"]["reason"]
        assert tick(store, engine)
    saved = store.get("jobs", job["id"])
    assert saved["status"] == "revision_incomplete" and saved["automatic_stop"]["code"] == "no_verified_progress"
    assert saved["revision"] == source["id"] and store.get("books", book["id"])["accepted"] is None
    assert store.get("revisions", source["id"])["chapters"][0]["text"] == text
    assert "repair_check" not in calls and all(calls.count(role) == 1 for role in ROLES)
    events = store.events(job["id"])
    assert any(row["kind"] == "review_committee" for row in events)


def test_fan_in_survives_interrupted_v2_coverage_without_repeating_roles(setup):
    calls = []
    guard = Lock()

    def transport(profile, messages, output, json_mode, task):
        with guard:
            calls.append(task)
        if task == "continuity_critic":
            return continuity_reply()
        if task in ROLES:
            return reply()
        assert task == "pov_review"
        return response('{"issues":[],"chapter_checks":[]}')

    gateway, job, book, revision = prepared(setup, transport, hard_calls=3)
    store = gateway.store
    with SqliteSaver.from_conn_string(":memory:") as saver:
        engine = Engine(store, gateway, saver)
        assert tick(store, engine)
        paused = store.get("jobs", job["id"])
        assert paused["status"] == "recoverable_error" and "预算硬上限" in paused["error"]
        assert sorted(calls) == sorted(ROLES)
        store.update_job(job["id"], status="queued", budget=dict(paused["budget"], hard_calls=6))
        assert tick(store, engine)
    final = store.get("jobs", job["id"])
    assert final["quality_report"]["committee"]["complete"]
    assert calls[-1] == "pov_review" and all(calls.count(role) == 1 for role in ROLES)
    assert sum(event["kind"] == "review_committee" for event in store.events(job["id"])) == 1


def test_high_policy_finding_blocks_automatic_acceptance_without_scheduling_repair(setup):
    def transport(profile, messages, output, json_mode, task):
        if task == "continuity_critic":
            return continuity_reply()
        if task == "compliance_critic":
            return reply([finding(task, action="delete", severity="critical")])
        if task == "editorial_critic":
            return reply()
        assert task == "pov_review"
        return response(encode(dict(issues=[], chapter_checks=[dict(chapter=1, pov="pass",
            quote_paragraph=1, reason="逐段核对叙述来源",
            segments=[dict(start=1, end=2, source="direct", quote_paragraph=1, source_paragraph=1)])])))

    gateway, job, _, source = prepared(setup, transport)
    with SqliteSaver.from_conn_string(":memory:") as saver:
        assert tick(gateway.store, Engine(gateway.store, gateway, saver))
    final = gateway.store.get("jobs", job["id"])
    blocker, = final["quality_report"]["verifications"]
    assert blocker["status"] == "unresolved" and blocker["category"] == "合规"
    assert final["stage"] == "finish" and final["repair_queue"] == []
    assert final["revision"] == source["id"]
