import copy
import json
import pytest
from fastapi.testclient import TestClient
from agent_runtime.api import create_app
from agent_runtime.event_ledger import EventLedger
from agent_runtime.change_impact import analyze_change
from agent_runtime.story_state import body_sections
from agent_runtime.provider import ProviderResponse
from test_agent_reliability import make_service
from test_agent_runtime import FakeProvider


def event(quote, after, *, local="e1", kind="item", name="钥匙", attr="holder", before=None, time=None, operation="assert", **extra):
    return {"local_id": local, "kind": kind, "name": name, "attribute": attr, "before": before,
            "after": after, "evidence": quote, "time_section": time, "operation": operation, **extra}


def confirm_all(ledger, sources, relations=(), coverage=()):
    ledger.confirm(sources, list(ledger.data["events"]), relations=relations, coverage=coverage, actor="test_fixture")


def test_same_chapter_transfers_are_not_duplicate_latest_values():
    text = "我把钥匙交给同事。同事把钥匙还给我。"
    ledger = EventLedger()
    ids = ledger.ingest("section:1", text, [
        event("我把钥匙交给同事。", "同事", before="我", operation="transition", local="give"),
        event("同事把钥匙还给我。", "我", before="同事", operation="transition", local="return")], section=1)
    assert ledger.view()["states"] == {}  # Proposals cannot become facts.
    confirm_all(ledger, {"section:1": text}, relations=[{"left": ids["section:1:give"], "right": ids["section:1:return"], "relation": "before"}])
    assert len(ledger.view()["events"]) == 2
    assert ledger.lookup("item:钥匙:holder")["values"] == ["我"]


def test_owner_and_holder_are_independent_and_old_owner_is_not_migrated():
    ledger = EventLedger()
    text = "钥匙属于我，暂由同事保管。"
    ledger.ingest("setting", text, [event(text, "我", attr="owner"), event(text, "同事", local="held")])
    confirm_all(ledger, {"setting": text})
    assert ledger.lookup("item:钥匙:owner")["values"] == ["我"]
    assert ledger.lookup("item:钥匙:holder")["values"] == ["同事"]
    assert EventLedger({"legacy_owner": "我"}).view()["states"] == {}


def test_flashback_anchor_and_knowledge_accumulation():
    ledger = EventLedger()
    texts = {"section:1": "今天钥匙在同事手里。", "section:2": "我想起昨日钥匙还在我手里。", "section:3": "我知道地址，也读到了密码。"}
    ledger.ingest("section:1", texts["section:1"], [event(texts["section:1"], "同事", time=2)], section=1)
    ledger.ingest("section:2", texts["section:2"], [event(texts["section:2"], "我", time=1)], section=2)
    ledger.ingest("section:3", texts["section:3"], [
        event("我知道地址", "地址", kind="character", name="我", attr="knowledge", local="a"),
        event("读到了密码", "密码", kind="character", name="我", attr="knowledge", local="b")], section=3)
    confirm_all(ledger, texts)
    assert ledger.lookup("item:钥匙:holder")["values"] == ["同事"]
    assert ledger.lookup("character:我:knowledge")["values"] == ["地址", "密码"]
    assert "character:我:knowledge" not in ledger.context(before_section=3)["states"]


def test_unknown_order_is_not_guessed_and_cycles_are_transactional():
    ledger = EventLedger()
    texts = {"section:1": "钥匙在我手里。", "section:2": "钥匙在同事手里。"}
    a = ledger.ingest("section:1", texts["section:1"], [event(texts["section:1"], "我")], section=1)["section:1:e1"]
    b = ledger.ingest("section:2", texts["section:2"], [event(texts["section:2"], "同事")], section=2)["section:2:e1"]
    confirm_all(ledger, texts)
    assert ledger.lookup("item:钥匙:holder")["status"] == "unknown"
    snapshot = copy.deepcopy(ledger.data)
    with pytest.raises(ValueError, match="cycle"):
        ledger.confirm(texts, relations=[{"left": a, "right": b, "relation": "before"}, {"left": b, "right": a, "relation": "before"}])
    assert ledger.data == snapshot
    ledger.confirm(texts, relations=[{"left": b, "right": a, "relation": "after"}])
    assert ledger.lookup("item:钥匙:holder")["values"] == ["同事"]


def test_simultaneous_conflict_and_unknown_precondition():
    ledger = EventLedger()
    text = "钥匙在我手里。钥匙在同事手里。"
    mapping = ledger.ingest("section:1", text, [event("钥匙在我手里。", "我", local="a"), event("钥匙在同事手里。", "同事", local="b")], section=1)
    confirm_all(ledger, {"section:1": text}, relations=[{"left": mapping["section:1:a"], "right": mapping["section:1:b"], "relation": "same_time"}])
    assert ledger.view()["conflicts"][0]["kind"] == "simultaneous_states"
    ledger2 = EventLedger()
    ledger2.ingest("section:1", "我开门。", [event("我开门。", "我", preconditions=[{"kind": "item", "name": "钥匙", "attribute": "holder", "value": "我"}])], section=1)
    confirm_all(ledger2, {"section:1": "我开门。"})
    assert not ledger2.view()["conflicts"] and ledger2.view()["information_gaps"]


def test_source_changes_invalidate_events_relations_and_coverage():
    ledger = EventLedger()
    text = "钥匙在我手里。"
    ledger.ingest("section:1", text, [event(text, "我")], section=1)
    confirm_all(ledger, {"section:1": text}, coverage=[{"source": "section:1", "keys": ["item:钥匙:holder"]}])
    ledger.invalidate({"section:1": "钥匙不见了。"})
    assert ledger.view()["states"] == {} and not ledger.data["coverage"]
    assert ledger.view()["events"][0]["status"] == "stale"
    with pytest.raises(ValueError, match="stale"):
        ledger.confirm({"section:1": "钥匙不见了。"}, list(ledger.data["events"]))


SETTING = "第二节开始前，同事已把唯一钥匙交还给我。"
FIRST = "午后，我把唯一钥匙交给同事，她收进了口袋。"
SECOND = "傍晚，钥匙还在同事身上。我没有钥匙，只能在门口等她。"
THIRD = "我拿着那把钥匙，打开了仓库门。"
UPDATED = "傍晚去仓库前，同事已经把钥匙交还给我。我收好钥匙，到门口后拿出来开了门。"


def fixture_ledger(setting=SETTING, second=SECOND, *, candidate=False):
    ledger = EventLedger()
    body = f"1\n{FIRST}\n2\n{second}\n3\n{THIRD}\n"
    sources = {"setting": setting, **{f"section:{n}": text for n, text in body_sections(body).items()}}
    ledger.ingest("setting", setting, [event(setting, "我", time=2)])
    ledger.ingest("section:1", FIRST, [event(FIRST, "同事", before="我", time=1, operation="transition")], section=1)
    ledger.ingest("section:2", second, [event(second, "同事", time=2)], section=2)
    ledger.ingest("section:3", THIRD, [event(THIRD, "我", time=3)], section=3)
    if not candidate:
        confirm_all(ledger, sources, coverage=[{"source": f"section:{n}", "keys": ["item:钥匙:holder"]} for n in (1, 2, 3)])
    return ledger, body, sources


def test_impact_from_second_section_only_second_is_affected():
    ledger, body, _ = fixture_ledger()
    report = analyze_change(body, SETTING, ledger, scope={"from_section": 2, "confirmed": True}, editable=[2])
    assert report["ready"] and report["affected_sections"] == [2]
    assert [r["impact"] for r in report["sections"]] == ["unaffected", "affected", "unaffected"]
    assert not report["sections"][0]["editable"]


def test_protection_missing_scope_and_candidates_block_automatic_change():
    ledger, body, _ = fixture_ledger()
    report = analyze_change(body, SETTING, ledger, scope={"from_section": 2, "confirmed": True}, editable=[3])
    assert not report["ready"] and report["protected_sections"] == [2]
    assert not analyze_change(body, SETTING, ledger)["ready"]
    ledger, body, _ = fixture_ledger(candidate=True)
    assert not analyze_change(body, SETTING, ledger, scope={"from_section": 2, "confirmed": True})["ready"]


def test_knowledge_addition_does_not_erase_unrelated_topics_and_explicit_boundary_is_enforced():
    setting = "第三节之前不得知道地址。"
    body = "1\n我拿到密码。\n2\n我已经知道地址。\n3\n我读信后知道地址。\n"
    texts = {"setting": setting, **{f"section:{n}": t for n, t in body_sections(body).items()}}
    ledger = EventLedger()
    ledger.ingest("setting", setting, [event(setting, "地址", kind="character", name="我", attr="knowledge", time=3, operation="availability")])
    for n, text in body_sections(body).items():
        ledger.ingest(f"section:{n}", text, [event(text, "密码" if n == 1 else "地址",
            kind="character", name="我", attr="knowledge", time=n)], section=n)
    confirm_all(ledger, texts, coverage=[{"source": f"section:{n}", "keys": ["character:我:knowledge"]} for n in (1, 2, 3)])
    report = analyze_change(body, setting, ledger, scope={"mode": "global", "from_section": 0, "confirmed": True})
    assert report["ready"] and report["affected_sections"] == [2]
    assert ledger.lookup("character:我:knowledge")["values"] == ["地址", "密码"]


class EventEditProvider(FakeProvider):
    def __init__(self, illegal=False):
        super().__init__()
        self.illegal = illegal
    def chat(self, messages, **kwargs):
        if "IMPACT:" in messages[-1]["content"]:
            self.calls.append(messages)
            return ProviderResponse(json.dumps({"edits": [{"section_number": 1 if self.illegal else 2, "content": UPDATED}]}),
                                    "event-edit", 1, {"total_tokens": 10}, "fake")
        return super().chat(messages, **kwargs)


def prepared(service):
    state = service.create_run(workflow_mode="advanced", premise="钥匙交接测试", initial_plan={"setting_markdown": SETTING,
        "outline_markdown": "1 交出钥匙。2 核对交还。3 开门。", "section_count": 3})
    state, store = service.repository.find(state.run_id)
    for n, text in ((1, FIRST), (2, SECOND), (3, THIRD)):
        service._append_body_section(state, store, n, text)
    state.phase, state.status = "review", "created"
    state.input.update(revision_kind="setting_change", revision_requested="第二节写出归还", editable_sections=[2])
    sources = service._story_sources(state)
    ledger = EventLedger()
    for source, (text, _, n) in sources.items():
        ledger.ingest(source, text, [event(SETTING if source == "setting" else text,
            "同事" if source in {"section:1", "section:2"} else "我", time=2 if source == "setting" else n)])
    state.story_state["event_ledger"] = ledger.data
    store.save(state)
    result = service.confirm_story_events(state.run_id, event_ids=list(ledger.data["events"]),
        coverage=[{"source": f"section:{n}", "keys": ["item:钥匙:holder"]} for n in (1, 2, 3)],
        expected_revision=state.revision, actor="test_fixture")
    service.configure_change_impact(state.run_id, from_section=2, enabled=True, expected_revision=result["run_revision"])
    return service.get_state(state.run_id)


def test_service_preserves_protected_text_and_revision_provenance(tmp_path):
    service = make_service(tmp_path, EventEditProvider())
    state = prepared(service)
    before = service._artifact_text(state, "body")
    state = service.advance(state.run_id)
    after = service._artifact_text(state, "body")
    assert body_sections(after)[1] == body_sections(before)[1] and body_sections(after)[3] == body_sections(before)[3]
    assert body_sections(after)[2] == UPDATED and state.input["event_change"]["completed"]
    assert len(service.provider.calls) == 2  # One rewrite + one review, no model impact scan.
    assert len(state.input["body_versions"]) == 1


def test_event_scope_rejects_model_expanding_edit_and_stale_confirmation(tmp_path):
    service = make_service(tmp_path, EventEditProvider(illegal=True))
    state = prepared(service)
    original = service._artifact_text(state, "body")
    with pytest.raises(Exception, match="unaffected/protected"):
        service.advance(state.run_id)
    assert service._artifact_text(service.get_state(state.run_id), "body") == original
    with pytest.raises(ValueError, match="version"):
        service.confirm_story_events(state.run_id, expected_revision=0)


def test_api_confirm_and_impact_require_versions_and_reads_never_call_model(tmp_path):
    service = make_service(tmp_path, EventEditProvider())
    state = prepared(service)
    client = TestClient(create_app(service))
    count = len(service.provider.calls)
    assert client.get(f"/api/runs/{state.run_id}/story-state").json()["event_ledger"]["established"]
    assert client.get(f"/api/runs/{state.run_id}/change-impact").json()["ready"]
    assert len(service.provider.calls) == count
    assert client.post(f"/api/runs/{state.run_id}/story-state/confirm", json={"expected_revision": 0}).status_code == 409
    assert client.post(f"/api/runs/{state.run_id}/change-impact", json={"from_section": 2}).status_code == 422
