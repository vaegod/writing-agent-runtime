import json
from threading import Barrier, Lock

from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Send
import pytest

from agent_runtime.config import load_settings
from agent_runtime.v2.api import create_app
from agent_runtime.v2.context import ContextBuilder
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
    context = ContextBuilder().build(job, book, revision)
    return run_review_committee(gateway, job, book, revision, op, anchored, story_context=context)


def test_send_fanout_overlaps_three_transports_and_reduces_all_findings(setup):
    barrier = Barrier(3)
    seen = []
    writes = Lock()
    quotes = {
        "continuity_critic": "我收好铜钥匙。",
        "editorial_critic": "我停在门口等那封未送到的回信。",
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
            assert payload["tool_choice"] == "auto"
            assert {tool["name"] for tool in payload["工具"]} == {"query_story_graph", "get_chapter_excerpt"}
            return response(encode(dict(content="", tool_calls=[
                dict(name="get_chapter_excerpt", args=dict(chapter=1, max_chars=15))
            ])))
        assert sum(message["role"] == "tool" for message in payload["对话"]) == 3
        assert "上限" in payload["对话"][-1]["content"]
        return reply()

    gateway, job, book, revision = prepared(setup, transport)
    report = run(gateway, job, book, revision)["committee"]
    assert report["complete"] and report["tool_calls"] == 3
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
            manuscript = next(json.loads(message["content"]) for message in payload["对话"]
                              if message["role"] == "user" and message["content"].startswith('{"版本"'))
            assert ("故事状态摘要" in manuscript) == (role == "continuity_critic")
            assert "机械预检" not in manuscript and "篇幅检查" not in manuscript
            if role == "continuity_critic":
                assert {"分类故事状态", "事实说明", "故事事实"} <= manuscript["故事状态摘要"].keys()
                assert "另一处独立" in payload["对话"][0]["content"]
                assert "repetition 指" in payload["对话"][0]["content"]
                assert "未交代的幕后假设" in payload["对话"][0]["content"]
            elif role == "compliance_critic":
                assert "## 分级和处置" not in prompt and "fanqie-policy.md" not in prompt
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
    issues = {item["review_source"]: item for item in result["issues"]}
    assert issues["compliance_critic"]["committee_action"] == "delete"
    assert issues["continuity_critic"]["committee_action"] == "manual_review"
    assert issues["continuity_critic"]["protected"]
    assert issues["editorial_critic"]["committee_action"] == "delete"
    assert [(note["winner_role"], note["finding"]["critic_role"])
            for note in result["committee"]["conflict_resolutions"]] == [
                ("compliance_critic", "continuity_critic"),
            ]
    lower = arbiter_node({"findings": rows[:2]}, revision=rev)["review"]
    assert {item["review_source"]: item["committee_action"] for item in lower["issues"]} == {
        "continuity_critic": "preserve", "editorial_critic": "manual_review",
    }
    assert lower["committee"]["conflict_resolutions"][0]["finding"]["critic_role"] == "editorial_critic"


def test_same_anchor_preserves_policy_and_anchored_causality_in_separate_domains():
    rev = dict(id="r", chapters=[dict(number=1, text="机器的电源已经断开。\n屏幕仍显示运转中。")])
    policy = finding("compliance_critic", anchor=2, quote="屏幕仍显示运转中。", action="manual_review")
    cause = finding("continuity_critic", anchor=2, quote=policy.quote, category="continuity",
                    related=[dict(chapter=1, paragraph_anchor=1, quote="机器的电源已经断开。")])
    result = arbiter_node({"findings": [policy, cause]}, revision=rev)["review"]
    assert {row["category"]: row["defect_type"] for row in result["issues"]} == {
        "合规": "uncertain", "因果": "contradiction",
    }
    assert not result["committee"]["merged_findings"] and not result["committee"]["conflict_resolutions"]


def test_low_continuity_and_repetition_are_advisory_with_original_evidence():
    rev = dict(id="r", chapters=[dict(number=1, text="我收好铜钥匙。")])
    rows = [finding("continuity_critic", category=category, severity="low")
            for category in ("continuity", "repetition")]
    result = arbiter_node({"findings": rows}, revision=rev)["review"]
    assert result["issues"] == []
    assert {row["finding"]["category"]: row["finding"]["quote"]
            for row in result["committee"]["advisory_notes"]} == {
        "continuity": "我收好铜钥匙。", "repetition": "我收好铜钥匙。",
    }


def test_continuity_preserves_medium_and_high_repetition_and_causality_in_separate_domains():
    earlier = "警铃响过一次，随后控制台显示已复位。"
    later = "警铃第一次响起，控制台还在等待复位。"
    revision = dict(id="r", chapters=[dict(number=1, text=f"{earlier}\n{later}")])
    related = [dict(chapter=1, paragraph_anchor=1, quote=earlier)]
    findings = [
        finding("continuity_critic", anchor=2, quote=later, category=category,
                severity=severity, related=related)
        for category, severity in (("repetition", "medium"), ("continuity", "high"))
    ]
    result = arbiter_node({"findings": findings}, revision=revision)["review"]
    assert {(i["category"], i["defect_type"], i["committee_severity"]) for i in result["issues"]} == {
        ("重复", "replayed_event", "medium"), ("因果", "contradiction", "high"),
    }
    assert not result["committee"]["advisory_notes"]


@pytest.mark.parametrize("other_severity,winner_evidence", [("medium", 0), ("high", 1)])
def test_same_domain_duplicate_ranks_severity_before_verified_evidence(other_severity, winner_evidence):
    rev = dict(id="r", chapters=[dict(number=1, text="我收好铜钥匙。\n门上的锁已经换了。")])
    bare = finding("continuity_critic", category="continuity")
    sourced = finding("continuity_critic", category="departure", severity=other_severity,
                       related=[dict(chapter=1, paragraph_anchor=2, quote="门上的锁已经换了。")])
    result = arbiter_node({"findings": [bare, sourced]}, revision=rev)["review"]
    winner, = result["issues"]
    assert winner["committee_severity"] == "high"
    assert len(winner["related_evidence"]) == winner_evidence
    assert len(result["committee"]["merged_findings"]) == 1


def test_compliance_repetition_is_out_of_role_even_at_high_severity(setup):
    def transport(profile, messages, output, json_mode, task):
        if task == "continuity_critic":
            return continuity_reply()
        if task == "compliance_critic":
            payload = json.loads(messages[1]["content"])
            allowed = payload["对话"][0]["content"].split("category 只能使用 ")[-1]
            assert "repetition" not in allowed
            return reply([finding(task, category="repetition", severity="high")])
        return reply()

    gateway, job, book, revision = prepared(setup, transport)
    result = run(gateway, job, book, revision)
    assert result["committee"]["complete"] and result["issues"] == []
    note, = result["committee"]["advisory_notes"]
    assert note["reason"] == "out_of_role" and note["finding"]["category"] == "repetition"


@pytest.mark.parametrize("count,complete", [(3, True), (4, False)])
def test_editorial_schema_enforces_short_single_paragraph_quotes_and_three_findings(count, complete, setup):
    quote = "我停在门口等那封未送到的回信。"

    def transport(profile, messages, output, json_mode, task):
        if task == "continuity_critic":
            return continuity_reply()
        if task == "editorial_critic":
            payload = json.loads(messages[1]["content"])
            schema = payload["JSON_CONTRACT"]
            assert schema["properties"]["findings"]["maxItems"] == 3
            properties = schema["$defs"]["_EditorialFinding"]["properties"]
            assert properties["paragraph_anchor"]["type"] == "integer"
            assert properties["quote"]["minLength"] == 10 and properties["quote"]["maxLength"] == 30
            assert properties["issue_summary"]["maxLength"] == properties["action_detail"]["maxLength"] == 30
            assert output == 4096
            return reply([finding(task, quote=quote, anchor=1, severity="medium")] * count)
        return reply()

    gateway, job, book, revision = prepared(setup, transport, quote)
    result = run(gateway, job, book, revision)["committee"]
    assert result["complete"] is complete
    assert result["roles"]["editorial_critic"]["findings_count"] == (3 if complete else 0)
    assert bool(result["roles"]["editorial_critic"]["error"]) is not complete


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


@pytest.mark.parametrize("mode,invalid_key", [("committee", False), ("committee", True), ("single", False)])
def test_perspective_source_keys_avoid_redundant_recheck_and_keep_the_existing_fallback(
    setup, mode, invalid_key,
):
    original = "我站在门口，听见钟响。"
    calls = []

    def transport(profile, messages, output, json_mode, task):
        if task == "continuity_critic":
            return continuity_reply()
        if task in {"editorial_critic", "compliance_critic"}:
            return reply()
        if task == "review":
            return response('{"issues":[],"chapter_checks":[]}')
        assert task == "pov_review"
        payload = json.loads(messages[1]["content"])
        segment = dict(start=1, end=1, source="direct", quote_paragraph=1)
        if mode == "single":
            assert "来源段落候选" in payload and "来源选项" not in payload
            assert "quote_paragraph与source_paragraph只写当前正文段落id" in payload["任务"]
            segment["source_paragraph"] = 1
        elif not calls:
            assert "来源段落候选" not in payload
            assert payload["来源选项"][0] == dict(key="1:direct:1", chapter=1, source="direct", paragraph=1)
            example = payload["JSON_CONTRACT"]["chapter_checks"][0]["segments"][0]
            assert example["source_key"] == "1:direct:1" and "source_paragraph" not in example
            segment["source_key"] = "2:direct:1" if invalid_key else "1:direct:1"
        else:
            assert "当前来源原文" in payload and "程序未通过原因" in payload
            segment["source_quote"] = original
        calls.append(payload)
        return response(encode(dict(issues=[], chapter_checks=[dict(
            chapter=1, pov="pass", quote=original, reason="已核对全文来源", segments=[segment],
        )])))

    gateway, job, _, _ = prepared(setup, transport, original, kind="review")
    gateway.store.update_job(job["id"], review_mode=mode)
    with SqliteSaver.from_conn_string(":memory:") as saver:
        assert tick(gateway.store, Engine(gateway.store, gateway, saver))
    report = gateway.store.get("jobs", job["id"])["quality_report"]
    assert report["coverage"][0]["pov"] == "pass"
    assert len(calls) == 1 + invalid_key
    if mode == "committee":
        assert report["committee"]["pov_supplement"]["primary_batches"] == 1
        assert report["committee"]["pov_supplement"]["source_rechecks"] == int(invalid_key)
    else:
        assert "committee" not in report
