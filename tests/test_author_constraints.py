import pytest

from agent_runtime.knowledge_gates import check_gates, validate_gates
from agent_runtime.service import AgentError
from test_agent_reliability import make_service, to_review
from test_four_stages import FocusedProvider, partial_draft


def test_literal_reveal_is_checked_per_section():
    gates = [{"literal": "临川", "not_before_section": 3}]
    assert check_gates("1\n不知道目的地。\n2\n还在寻找。\n3\n寄往临川。\n", gates) == []
    assert check_gates("1\n不知道。\n2\n寄往临川。\n3\n再核对收据。\n", gates)[0]["section_number"] == 2
    with pytest.raises(ValueError):
        validate_gates([{"literal": "", "not_before_section": 3}])


def test_reveal_gate_blocks_export_without_model_judgment(tmp_path):
    service = make_service(tmp_path)
    state = to_review(service)
    _, store = service.repository.find(state.run_id)
    state.input["knowledge_gates"] = [{"literal": "林晚", "not_before_section": 2}]
    store.save(state)
    attempts = state.model["budget"]["attempts"]
    state = service.advance(state.run_id)
    assert state.phase == "review" and state.status == "created"
    assert state.model["budget"]["attempts"] == attempts
    assert state.input["knowledge_gate_check"]["passed"] is False


def test_complete_setting_document_is_not_nested_on_adoption(tmp_path):
    service = make_service(tmp_path, FocusedProvider())
    state = partial_draft(service)
    response = service.request_targeted_edit(state.run_id, "setting", "改设定")
    state, store = service.repository.find(state.run_id)
    message = service._find_conversation_message(state, response["message"]["id"])
    message["proposal"]["data"]["setting_markdown"] = "# 设定\n\n### 主导语\n旧导语。\n\n## 故事设定\n林晚是律师。"
    store.save(state)
    service.apply_chat_message(state.run_id, message["id"])
    setting = service._artifact_text(service.get_state(state.run_id), "setting")
    assert setting.count("## 故事设定") == 1 and "旧导语。" not in setting


def test_author_scope_rejects_modifying_protected_chapter(tmp_path):
    from dataclasses import replace
    from test_agent_reliability import RevisionProvider
    service = make_service(tmp_path, RevisionProvider())
    state = to_review(service)
    _, store = service.repository.find(state.run_id)
    state.input["editable_sections"] = [2]
    store.save(state)
    original = service._artifact_text(state, "body")
    service.advance(state.run_id)
    with pytest.raises(AgentError, match="author-protected"):
        service.advance(state.run_id)
    assert service._artifact_text(service.get_state(state.run_id), "body") == original


def test_manual_review_can_resume_partial_draft_without_erasing_model_opinion(tmp_path):
    service = make_service(tmp_path)
    state = partial_draft(service)
    _, store = service.repository.find(state.run_id)
    state.phase, state.status = "review", "blocked"
    state.input["resume_after_review"] = "draft"
    state.input["review"] = {"passed": False, "issues": ["model disagreement"]}
    store.save(state)
    state = service.decide_review(state.run_id, "accept", "已核对交接和第一节原文，无硬约束冲突")
    assert state.phase == "draft" and state.draft["next_section"] == 2
    assert state.input["review"]["passed"] is False
    assert state.input["manual_review_decisions"][-1]["decision"] == "accept"


def test_manual_acceptance_cannot_bypass_author_reveal_gate(tmp_path):
    service = make_service(tmp_path)
    state = to_review(service)
    _, store = service.repository.find(state.run_id)
    state.input["knowledge_gates"] = [{"literal": "林晚", "not_before_section": 3}]
    store.save(state)
    with pytest.raises(AgentError, match="author constraints"):
        service.decide_review(state.run_id, "accept", "accept")
