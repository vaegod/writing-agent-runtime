import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_runtime.api import create_app
from agent_runtime.models import PHASE_STAGE, RunState
from agent_runtime.provider import ProviderResponse
from agent_runtime.service import AgentError
from test_agent_reliability import make_service
from test_agent_runtime import FakeProvider


LEAD = "这是一段用于验证流程的完整导语。" * 12


def imported_plan():
    return {"clean_title": "已有标题", "lead": LEAD, "setting_markdown": "林晚在车站等待。",
            "character_names": ["林晚"], "outline_markdown": "1 等待。\n2 找回物品。", "section_count": 2}


def partial_draft(service):
    state = service.create_run(workflow_mode="advanced", premise="主角追回成果")
    state = service.advance_stage(state.run_id)
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    return service.advance_stage(state.run_id)


class FocusedProvider(FakeProvider):
    no_impact = False
    invalid_impact = False

    def chat(self, messages, **kwargs):
        user = messages[-1]["content"]
        if "FOCUSED EDIT of package" in user:
            payload = {"reply": "已提出新的标题与导语，等待采用。", "proposal": {
                "artifact_key": "title_lead", "content": "新的标题与导语", "data": {
                    "clean_title": "新的标题", "lead": LEAD, "alternatives": []}}}
        elif "FOCUSED EDIT of setting" in user:
            payload = {"reply": "建议将主角身份改为律师。", "proposal": {
                "artifact_key": "setting", "content": "林晚是律师。", "data": {
                    "setting_markdown": "林晚是律师。", "character_names": ["林晚"],
                    "story_delta": [{"kind": "character", "name": "林晚", "attribute": "identity",
                                     "value": "律师", "evidence": "林晚是律师。"}]}}}
        elif "<REVISION_MODE>" in user:
            payload = {"impact_analysis": [] if self.no_impact else [
                {"section_number": 1, "reason": "身份发生变化", "evidence": "不存在的原文" if self.invalid_impact else "林晚完成第1节行动。"}],
                "edits": [] if self.no_impact else [
                    {"section_number": 1, "content": "林晚以律师身份完成第1节行动。", "story_delta": []}]}
        else:
            return super().chat(messages, **kwargs)
        self.calls.append(messages)
        return ProviderResponse(json.dumps(payload, ensure_ascii=False), "focused", 1, {"total_tokens": 10}, "fake")


def test_four_stages_are_derived_for_old_states(tmp_path):
    state = RunState.new(run_id="old", project_dir=str(tmp_path), premise="test", title_hint=None, genre_hint=None)
    for phase, expected in PHASE_STAGE.items():
        state.phase = phase
        payload = state.to_dict()
        assert payload["stage"] == expected
        assert RunState.from_dict(payload).phase == phase
    assert set(PHASE_STAGE.values()) == {"planning", "drafting", "revision", "export"}


def test_default_planning_skips_topic_and_stops_for_outline_approval(tmp_path):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="已经有明确构想")
    assert state.phase == "package"
    state = service.advance_stage(state.run_id)
    assert state.phase == "outline" and state.status == "waiting_approval"
    assert len(service.provider.calls) == 3
    assert not any("<PHASE>topic</PHASE>" in messages[-1]["content"] for messages in service.provider.calls)


def test_complete_import_requires_no_model_call_before_writing(tmp_path):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="已有规划", initial_plan=imported_plan())
    state = service.advance_stage(state.run_id)
    assert state.status == "waiting_approval" and len(service.provider.calls) == 0
    assert service._artifact_text(state, "outline") == imported_plan()["outline_markdown"] + "\n"
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    state = service.advance_stage(state.run_id)
    assert state.draft["next_section"] == 2 and len(service.provider.calls) == 1


def test_partial_import_only_generates_missing_planning_outputs(tmp_path):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="已有大纲", initial_plan={"outline_markdown": "用户提供的大纲", "section_count": 2})
    state = service.advance_stage(state.run_id)
    assert state.status == "waiting_approval" and len(service.provider.calls) == 2
    assert service._artifact_text(state, "outline").strip() == "用户提供的大纲"


def test_title_only_edit_preserves_body_and_current_writing_position(tmp_path):
    service = make_service(tmp_path, FocusedProvider())
    state = partial_draft(service)
    original = service._artifact_text(state, "body")
    original_lead = state.input["package"]["lead"]
    response = service.chat(state.run_id, "只改标题：突出追回成果")
    state = RunState.from_dict(service.apply_chat_message(state.run_id, response["message"]["id"])["run"])
    assert state.phase == "draft" and state.draft["next_section"] == 2
    assert service._artifact_text(state, "body") == original
    assert "新的标题" in service._artifact_text(state, "setting")
    assert state.input["package"]["clean_title"] == "新的标题"
    assert state.input["package"]["lead"] == original_lead


def test_setting_edit_rechecks_affected_body_then_resumes_next_section(tmp_path):
    service = make_service(tmp_path, FocusedProvider())
    state = partial_draft(service)
    response = service.request_targeted_edit(state.run_id, "setting", "将主角改为律师")
    state = RunState.from_dict(service.apply_chat_message(state.run_id, response["message"]["id"])["run"])
    assert state.phase == "review" and state.input["resume_after_review"] == "draft"
    state = service.advance_stage(state.run_id)
    assert state.phase == "draft" and state.draft["next_section"] == 2
    assert "以律师身份" in service._artifact_text(state, "body")
    assert state.input["last_setting_impact"][0]["section_number"] == 1
    assert not any(c["name"] == "final_submission" and c["status"] == "pending" for c in state.checkpoints)


def test_setting_edit_with_no_impact_does_not_rewrite_body(tmp_path):
    provider = FocusedProvider()
    provider.no_impact = True
    service = make_service(tmp_path, provider)
    state = partial_draft(service)
    original = service._artifact_text(state, "body")
    response = service.request_targeted_edit(state.run_id, "setting", "调整背景说明")
    service.apply_chat_message(state.run_id, response["message"]["id"])
    state = service.advance_stage(state.run_id)
    assert state.phase == "draft" and service._artifact_text(state, "body") == original


def test_invalid_impact_evidence_blocks_without_overwriting_body(tmp_path):
    provider = FocusedProvider()
    provider.invalid_impact = True
    service = make_service(tmp_path, provider)
    state = partial_draft(service)
    original = service._artifact_text(state, "body")
    response = service.request_targeted_edit(state.run_id, "setting", "改为律师")
    service.apply_chat_message(state.run_id, response["message"]["id"])
    with pytest.raises(AgentError, match="impact evidence"):
        service.advance_stage(state.run_id)
    assert service._artifact_text(service.get_state(state.run_id), "body") == original


def test_api_stage_advancement_and_plan_import(tmp_path):
    service = make_service(tmp_path)
    with TestClient(create_app(service)) as client:
        response = client.post("/api/runs", json={"workflow_mode": "advanced", "premise": "已有构想", "initial_plan": imported_plan()})
        assert response.status_code == 201
        run_id = response.json()["run_id"]
        assert response.json()["stage"] == "planning"
        assert client.post(f"/api/runs/{run_id}/advance", json={}).status_code == 202
        state = client.get(f"/api/runs/{run_id}").json()
        assert state["status"] == "waiting_approval" and not service.provider.calls


def test_import_validation_happens_before_creating_a_run(tmp_path):
    service = make_service(tmp_path)
    with pytest.raises(AgentError, match="section_count"):
        service.create_run(workflow_mode="advanced", premise="test", initial_plan={"outline_markdown": "outline"})
    assert not list(service.settings.story_root.iterdir())


def test_setting_can_be_adopted_before_title_generation_and_is_not_regenerated(tmp_path):
    service = make_service(tmp_path, FocusedProvider())
    state = service.create_run(workflow_mode="advanced", premise="已有构想")
    response = service.request_targeted_edit(state.run_id, "setting", "主角是律师")
    service.apply_chat_message(state.run_id, response["message"]["id"])
    state = service.advance_stage(state.run_id)
    assert state.status == "waiting_approval"
    assert "林晚是律师" in service._artifact_text(state, "setting")
    assert not any("<PHASE>setting</PHASE>" in messages[-1]["content"] and "<CHAT_MODE>" not in messages[-1]["content"]
                   for messages in service.provider.calls)


def test_setting_change_before_first_section_requires_new_outline_confirmation(tmp_path):
    service = make_service(tmp_path, FocusedProvider())
    state = service.create_run(workflow_mode="advanced", premise="test", initial_plan=imported_plan())
    service.advance_stage(state.run_id)
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    response = service.request_targeted_edit(state.run_id, "setting", "修改主角身份")
    state = RunState.from_dict(service.apply_chat_message(state.run_id, response["message"]["id"])["run"])
    assert state.phase == "outline" and state.status == "created"
    assert state.checkpoints[-1]["status"] == "superseded"
    state = service.advance_stage(state.run_id)
    assert state.status == "waiting_approval" and state.checkpoints[-1]["status"] == "pending"


def test_review_stage_runs_bounded_revisions_until_final_confirmation(tmp_path):
    from test_agent_reliability import RevisionProvider, to_review
    service = make_service(tmp_path, RevisionProvider())
    state = to_review(service)
    state = service.advance_stage(state.run_id)
    assert state.phase == "submission" and state.status == "waiting_approval"
    assert state.input["review_revision_count"] == 1


def test_api_focused_edit_keeps_stage_until_adoption(tmp_path):
    service = make_service(tmp_path, FocusedProvider())
    state = partial_draft(service)
    with TestClient(create_app(service)) as client:
        response = client.post(f"/api/runs/{state.run_id}/focused-edit", json={"target": "package", "instruction": "换标题"})
        assert response.status_code == 200
        assert response.json()["run"]["stage"] == "drafting"
        message = response.json()["message"]
        adopted = client.post(f"/api/runs/{state.run_id}/chat/{message['id']}/apply")
        assert adopted.status_code == 200
        assert adopted.json()["run"]["input"]["package"]["clean_title"] == "新的标题"
