import copy
import json
import pytest
from agent_runtime.event_ledger import EventLedger
from agent_runtime.provider import ProviderResponse
from test_agent_reliability import make_service
from test_event_impact import prepared, EventEditProvider, event, fixture_ledger, SETTING
from agent_runtime.change_impact import analyze_change
from agent_runtime.story_state import body_sections


def test_identical_reextraction_preserves_confirmation_but_changed_interpretation_does_not():
    ledger = EventLedger()
    quote = "钥匙在我手里。"
    rows = [event(quote, "我")]
    ledger.ingest("section:1", quote, rows)
    ledger.confirm({"section:1": quote}, list(ledger.data["events"]))
    ledger.ingest("section:1", quote, rows)
    assert ledger.view()["established"]
    ledger.ingest("section:1", quote, [event(quote, "同事")])
    assert not ledger.view()["established"]


def test_ambiguous_duplicate_quote_requires_explicit_position():
    quote = "钥匙在我手里。"
    ledger = EventLedger()
    ledger.ingest("section:1", quote + quote, [event(quote, "我")])
    assert not ledger.data["events"] and ledger.data["rejected"]
    ledger.ingest("section:1", quote + quote, [event(quote, "我", start=len(quote))])
    assert len(ledger.data["events"]) == 1


def test_scope_fingerprint_changes_with_text_coverage_and_author_updates():
    ledger, body, _ = fixture_ledger()
    scope = {"from_section": 2, "confirmed": True}
    first = analyze_change(body, SETTING, ledger, scope=scope)["fingerprint"]
    second = analyze_change(body + "\n", SETTING, ledger, scope=scope)["fingerprint"]
    assert first != second
    ledger.data["coverage"].pop("section:2")
    assert not analyze_change(body, SETTING, ledger, scope=scope)["ready"]


def test_model_edits_are_reused_after_failed_staging(tmp_path, monkeypatch):
    service = make_service(tmp_path, EventEditProvider())
    state = prepared(service)
    original = service._stage_revision
    def interrupted(*args, **kwargs):
        raise OSError("staging interrupted")
    monkeypatch.setattr(service, "_stage_revision", interrupted)
    with pytest.raises(Exception, match="interrupted"):
        service.advance(state.run_id)
    assert len(service.provider.calls) == 1
    monkeypatch.setattr(service, "_stage_revision", original)
    state = service.advance(state.run_id, feedback="retry")
    assert len(service.provider.calls) == 2 and len(state.input["body_versions"]) == 1


def test_commit_resumes_without_second_generation(tmp_path, monkeypatch):
    service = make_service(tmp_path, EventEditProvider())
    state = prepared(service)
    original = service._commit_revision
    def interrupted(*args, **kwargs):
        raise OSError("before commit")
    monkeypatch.setattr(service, "_commit_revision", interrupted)
    with pytest.raises(Exception):
        service.advance(state.run_id)
    assert len(service.provider.calls) == 1
    monkeypatch.setattr(service, "_commit_revision", original)
    state = service.advance(state.run_id, feedback="retry")
    assert len(service.provider.calls) == 2 and len(state.input["body_versions"]) == 1


def test_missing_scope_pauses_without_model_call_and_confirm_resumes(tmp_path):
    service = make_service(tmp_path, EventEditProvider())
    state = prepared(service)
    state, store = service.repository.find(state.run_id)
    state.input["event_change"]["scope"] = None
    store.save(state)
    state = service.advance_stage(state.run_id)
    assert state.status == "blocked" and not service.provider.calls
    report = service.configure_change_impact(state.run_id, from_section=2, expected_revision=state.revision)
    assert report["ready"] and service.get_state(state.run_id).status == "created"
    service.advance_stage(state.run_id)
    assert len(service.provider.calls) == 2


def test_protected_raw_blocks_keep_whitespace(tmp_path):
    service = make_service(tmp_path, EventEditProvider())
    state = prepared(service)
    path = service._artifact_path(state, "body")
    # Whitespace at a chapter boundary belongs to the protected source block.
    original = path.read_text(encoding="utf-8").replace("1\n", "1\n  ", 1).replace("\n2\n", "  \n\n2\n", 1)
    path.write_text(original, encoding="utf-8")
    state = service.advance(state.run_id)
    changed = path.read_text(encoding="utf-8")
    assert changed.split("2\n", 1)[0] == original.split("2\n", 1)[0]
    assert changed.split("3\n", 1)[1] == original.split("3\n", 1)[1]


def test_batch_extraction_never_confirms_model_events(tmp_path):
    class Extractor(EventEditProvider):
        def chat(self, messages, **kwargs):
            if "events_by_source" in messages[0]["content"]:
                self.calls.append(messages)
                public = json.loads(messages[-1]["content"])
                payload = {"events_by_source": {s: [event(text, "我")] for s, text in public.items()}, "relations": []}
                return ProviderResponse(json.dumps(payload), "batch", 1, {}, "fake")
            return super().chat(messages, **kwargs)
    service = make_service(tmp_path, Extractor())
    state = service.create_run(workflow_mode="advanced", premise="事件", initial_plan={"setting_markdown": SETTING})
    before = service.get_state(state.run_id).revision
    result = service.extract_story_source(state.run_id, sources=["setting"], expected_revision=before)
    assert len(service.provider.calls) == 1
    assert result["event_ledger"]["events"][0]["status"] == "candidate"
    assert result["event_ledger"]["states"] == {}
    with pytest.raises(ValueError, match="version"):
        service.extract_story_source(state.run_id, sources=["setting"], expected_revision=before)


def test_manual_corrections_are_atomic_verified_and_versioned(tmp_path):
    service = make_service(tmp_path, EventEditProvider())
    state = service.create_run(workflow_mode="advanced", premise="人工补充", initial_plan={"setting_markdown": SETTING})
    result = service.confirm_story_events(state.run_id, add_events=[{"source": "setting", "event": event(SETTING, "我", time=2)}],
        expected_revision=state.revision, actor="test_fixture")
    assert result["event_ledger"]["established"]
    assert result["event_ledger"]["states"]["item:钥匙:holder"]["values"] == ["我"]
    current = service.get_state(state.run_id)
    snapshot = copy.deepcopy(current.story_state)
    with pytest.raises(ValueError, match="missing|Evidence"):
        service.confirm_story_events(state.run_id, add_events=[{"source": "setting", "event": event("不在原文中的引用。", "同事")}],
            expected_revision=current.revision, actor="test_fixture")
    assert service.get_state(state.run_id).story_state == snapshot
    with pytest.raises(ValueError, match="expected_revision"):
        service.confirm_story_events(state.run_id)


def test_later_dependent_protected_section_blocks_and_valid_transfer_resolves():
    from test_event_impact import THIRD, FIRST, SECOND
    from agent_runtime.event_ledger import fact_key
    ledger, _, _ = fixture_ledger()
    third = "同事拿着钥匙打开了门。"
    body = f"1\n{FIRST}\n2\n{SECOND}\n3\n{third}\n"
    ledger.ingest("section:3", third, [event(third, "同事", time=3)], section=3)
    sources = {"setting": SETTING, **{f"section:{n}": t for n, t in body_sections(body).items()}}
    ledger.confirm(sources, [i for i,e in ledger.data["events"].items() if e["status"] == "candidate"],
                   coverage=[{"source": "section:3", "keys": ["item:钥匙:holder"]}])
    report = analyze_change(body, SETTING, ledger, scope={"from_section": 2, "confirmed": True}, editable=[2])
    assert report["protected_sections"] == [3] and not report["ready"]
    third = "我把钥匙交给同事。同事拿着钥匙开了门。"
    body = f"1\n{FIRST}\n2\n{SECOND}\n3\n{third}\n"
    ids = ledger.ingest("section:3", third, [
        event("我把钥匙交给同事。", "同事", before="我", time=3, operation="transition", local="handoff"),
        event("同事拿着钥匙开了门。", "同事", time=3, local="open")], section=3)
    sources["section:3"] = third
    ledger.confirm(sources, list(ids.values()), relations=[{"left": ids["section:3:handoff"], "right": ids["section:3:open"], "relation": "before"}],
                   coverage=[{"source": "section:3", "keys": ["item:钥匙:holder"]}])
    report = analyze_change(body, SETTING, ledger, scope={"from_section": 2, "confirmed": True}, editable=[2])
    assert report["ready"] and report["affected_sections"] == [2]


def test_transition_at_change_boundary_requires_actual_order_not_narrative_guess():
    from test_event_impact import FIRST, SECOND, THIRD
    ledger, _, _ = fixture_ledger()
    second = "同事把钥匙交还给我。"
    body = f"1\n{FIRST}\n2\n{second}\n3\n{THIRD}\n"
    ids = ledger.ingest("section:2", second, [event(second, "我", before="同事", time=2, operation="transition")], section=2)
    sources = {"setting": SETTING, **{f"section:{n}": t for n,t in body_sections(body).items()}}
    ledger.confirm(sources, list(ids.values()), coverage=[{"source": "section:2", "keys": ["item:钥匙:holder"]}])
    report = analyze_change(body, SETTING, ledger, scope={"from_section": 2, "confirmed": True})
    assert not report["ready"] and report["sections"][1]["impact"] == "unknown"
    setting_id = next(i for i,e in ledger.data["events"].items() if e["source"] == "setting")
    ledger.confirm(sources, relations=[{"left": next(iter(ids.values())), "right": setting_id, "relation": "before"}])
    assert analyze_change(body, SETTING, ledger, scope={"from_section": 2, "confirmed": True})["ready"]
