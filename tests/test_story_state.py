from dataclasses import replace
from pathlib import Path
import json

from agent_runtime.memory import render_memory_context
from agent_runtime.models import RunState
from agent_runtime.provider import ProviderResponse
from agent_runtime.story_state import StoryLedger
from test_agent_reliability import make_service, to_review, RevisionProvider
from test_agent_runtime import FakeProvider


def fact(value, evidence, attribute="location", kind="character", name="Alice"):
    return {"kind": kind, "name": name, "attribute": attribute,
            "value": value, "evidence": evidence}


def test_unadopted_setting_does_not_enter_story_context():
    ledger = StoryLedger()
    ledger.replace_source("setting", "Alice is in Paris.", [fact("Paris", "Alice is in Paris.")],
                          path="setting.md", trust="pending")
    assert ledger.view()["entities"]["character"] == {}
    ledger.confirm(setting_only=True)
    assert ledger.view()["entities"]["character"]["Alice"]["location"]["value"] == "Paris"


def test_unsupported_quote_and_wrong_types_cannot_pollute_facts():
    ledger = StoryLedger()
    ledger.replace_source("section:1", "Alice is in Paris.",
                          [fact("Berlin", "Alice is in Berlin."), fact("false", "Alice", "alive")],
                          path="body.md", section=1, trust="accepted_draft")
    assert ledger.view()["entities"]["character"] == {}
    assert ledger.view()["rejected_facts"] == 2


def test_revision_removes_old_source_facts_and_restores_prior_state():
    ledger = StoryLedger()
    ledger.replace_source("section:1", "Alice is in Paris.", [fact("Paris", "Alice is in Paris.")],
                          path="body.md", section=1, trust="accepted_draft")
    ledger.replace_source("section:2", "Alice reached Berlin.", [fact("Berlin", "Alice reached Berlin.")],
                          path="body.md", section=2, trust="accepted_draft")
    assert "Berlin" in ledger.render()
    ledger.replace_source("section:2", "It began to rain.", [], path="body.md", section=2, trust="accepted_draft")
    assert ledger.view()["entities"]["character"]["Alice"]["location"]["value"] == "Paris"
    assert ledger.data["history"][-1]["previous"]["facts"][0]["value"] == "Berlin"


def test_future_chapter_does_not_leak_into_earlier_context():
    ledger = StoryLedger()
    ledger.replace_source("section:3", "Alice learned the secret.",
                          [fact("secret", "Alice learned the secret.", "knowledge")],
                          path="body.md", section=3, trust="accepted_draft")
    assert "learned the secret" not in ledger.render(before_section=3)
    assert "learned the secret" in ledger.render(before_section=4)


def test_external_edit_invalidates_confirmed_extraction():
    ledger = StoryLedger()
    ledger.replace_source("setting", "Alice is in Paris.", [fact("Paris", "Alice is in Paris.")],
                          path="setting.md", trust="author_confirmed")
    ledger.invalidate_stale({"setting": "Alice is in Berlin."})
    assert ledger.view()["entities"]["character"] == {}
    assert ledger.view()["unindexed_sources"] == ["setting"]


def test_old_run_state_loads_without_story_ledger(tmp_path):
    state = RunState.new(run_id="legacy", project_dir=str(tmp_path), premise="test", title_hint=None, genre_hint=None)
    payload = state.to_dict()
    payload.pop("story_state")
    assert RunState.from_dict(payload).story_state == {}


def test_current_artifact_recall_is_separate_from_foreign_story(tmp_path):
    service = make_service(tmp_path)
    service.settings = replace(service.settings, embedding_enabled=False)
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="Alice")
    _, store = service.repository.find(state.run_id)
    service._set_artifact(state, store, "setting", "setting.md", "Alice holds a silver key.")
    # A superseded local draft must not become an active fact source.
    (Path(state.project_dir) / "setting_old.md").write_text("Alice holds a golden key.", encoding="utf-8")
    foreign = service.settings.story_root / "another_story"
    foreign.mkdir()
    (foreign / "body.md").write_text("Alice owns a castle.", encoding="utf-8")
    result = service.search_memory(state.run_id, "Alice", 6)
    current = [hit for hit in result["hits"] if hit["source_type"] == "current_story"]
    refs = [hit for hit in result["hits"] if hit["source_type"] == "reference_material"]
    assert current and "silver key" in current[0]["snippet"]
    assert refs and "castle" in refs[0]["snippet"]
    assert all("golden key" not in hit["snippet"] for hit in result["hits"])


def test_unadopted_chat_proposal_visible_but_not_a_fact(tmp_path):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="test")
    service.chat(state.run_id, "Give me a new setting")
    result = service.get_story_state(state.run_id)
    assert result["pending_proposals"][0]["authority"] == "not_adopted"
    assert result["entities"]["character"] == {}


class FactsProvider(FakeProvider):
    def chat(self, messages, **kwargs):
        response = super().chat(messages, **kwargs)
        payload = json.loads(response.text)
        if "<PHASE>draft</PHASE>" in messages[-1]["content"]:
            quote = payload["content"]
            payload["story_delta"] = [fact("行动完成", quote, "status", "item", "任务")]
            return ProviderResponse(json.dumps(payload, ensure_ascii=False), response.prompt_hash,
                                    response.latency_ms, response.usage, response.model)
        return response


def test_generated_section_facts_commit_with_source_and_survive_reload(tmp_path):
    service = make_service(tmp_path, FactsProvider())
    state = to_review(service)
    stored = service.get_story_state(state.run_id)
    assert stored["entities"]["item"]["任务"]["status"]["section"] == 2
    assert stored["sources"]["section:1"]["facts"]
    assert service.get_state(state.run_id).story_state["sources"]["section:1"]["facts"]


def test_revision_without_extraction_clears_stale_section_facts(tmp_path):
    provider = RevisionProvider()
    service = make_service(tmp_path, provider)
    state = to_review(service)
    _, store = service.repository.find(state.run_id)
    text, path, section = service._story_sources(state)["section:1"]
    service._record_story_source(state, "section:1", text, [fact("Paris", text)], path=path, section=section)
    store.save(state)
    service.advance(state.run_id)
    state = service.advance(state.run_id)
    result = service.get_story_state(state.run_id)
    assert "Alice" not in result["entities"]["character"]
    assert "section:1" in result["unindexed_sources"]


def test_reference_prompt_does_not_describe_foreign_material_as_facts(tmp_path):
    service = make_service(tmp_path)
    history = service.settings.story_root / "history"
    history.mkdir()
    (history / "body.md").write_text("Alice is queen.", encoding="utf-8")
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="Alice")
    service.chat(state.run_id, "Plan Alice's story")
    prompt = service.provider.calls[-1][-1]["content"]
    assert "<REFERENCE_MATERIAL>" in prompt
    assert "do not import characters" in prompt
    assert "<STORY_STATE>" in prompt


def test_story_state_api_has_evidence_and_extraction_endpoint(tmp_path):
    from fastapi.testclient import TestClient
    from agent_runtime.api import create_app
    class ExtractProvider(FakeProvider):
        def chat(self, messages, **kwargs):
            if "Extract only explicit" in messages[0]["content"]:
                return ProviderResponse(json.dumps({"story_delta": [fact("Paris", "Alice is in Paris.")]}),
                                        "extract", 1, {}, "fake")
            return super().chat(messages, **kwargs)
    service = make_service(tmp_path, ExtractProvider())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="test")
    _, store = service.repository.find(state.run_id)
    service._set_artifact(state, store, "setting", "setting.md", "Alice is in Paris.")
    with TestClient(create_app(service)) as client:
        response = client.post(f"/api/runs/{state.run_id}/story-state/extract", json={"source": "setting"})
        assert response.status_code == 200
        assert response.json()["entities"]["character"]["Alice"]["location"]["evidence"] == "Alice is in Paris."
        assert client.get(f"/api/runs/{state.run_id}/story-state").status_code == 200
