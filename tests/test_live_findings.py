import json

import pytest

from agent_runtime.evaluation import CallBudget, MockProvider, full_workflow
from agent_runtime.provider import ProviderResponse
from agent_runtime.service import AgentError
from test_agent_reliability import make_service
from test_agent_runtime import FakeProvider


class LeadProvider(FakeProvider):
    def __init__(self, bad_repairs=False):
        super().__init__()
        self.initial_calls = 0
        self.repairs = 0
        self.bad_repairs = bad_repairs

    def chat(self, messages, **kwargs):
        if "Repair only the reader-facing" in messages[0]["content"]:
            self.repairs += 1
            return ProviderResponse(json.dumps({"lead": "字" * (257 if self.bad_repairs else 180)}),
                                    "repair", 1, {"total_tokens": 10}, "fake")
        response = super().chat(messages, **kwargs)
        if "<PHASE>package</PHASE>" in messages[-1]["content"]:
            self.initial_calls += 1
            payload = json.loads(response.text)
            payload["lead"] = "字" * 257
            return ProviderResponse(json.dumps(payload), "initial", 1, {"total_tokens": 10}, "fake")
        return response


def test_out_of_range_lead_is_repaired_without_regenerating_package(tmp_path):
    provider = LeadProvider()
    service = make_service(tmp_path, provider)
    state = service.advance(service.create_run(workflow_mode="advanced", premise="test").run_id)
    assert state.phase == "setting"
    assert len(state.input["package"]["lead"]) == 180
    assert provider.initial_calls == provider.repairs == 1
    assert state.model["budget"]["attempts"] == 2


def test_lead_repair_is_bounded_and_retry_reuses_cached_result(tmp_path):
    provider = LeadProvider(bad_repairs=True)
    service = make_service(tmp_path, provider)
    state = service.create_run(workflow_mode="advanced", premise="test")
    with pytest.raises(AgentError, match="two repairs"):
        service.advance(state.run_id)
    with pytest.raises(AgentError, match="two repairs"):
        service.advance(state.run_id, feedback="retry")
    assert provider.initial_calls == 1 and provider.repairs == 2


def test_isolated_full_workflow_executes_real_tool_dependencies(tmp_path):
    class LongEnoughMock(MockProvider):
        def chat(self, messages, **kwargs):
            response = super().chat(messages, **kwargs)
            if "<PHASE>draft</PHASE>" in messages[-1]["content"]:
                payload = json.loads(response.text)
                number = payload["section_number"]
                payload["content"] = f"我核对第{number}张车票的日期后，沿着站台找到等待失物的人。"
                return ProviderResponse(json.dumps(payload, ensure_ascii=False), "draft", 1, {}, "fake")
            return response
    provider = CallBudget(LongEnoughMock(), maximum=12)
    content = full_workflow(provider, {"brief": "写三节失物故事", "sections": 3, "target_chars": 100},
                            tmp_path, mock=False, skill_chars=12000)
    assert "等待失物" in content
    assert provider.workflow["tool_checks"] >= 5


def test_revision_call_has_edit_contract_not_review_contract(tmp_path):
    from test_agent_reliability import RevisionProvider, to_review
    class ContractProvider(RevisionProvider):
        def chat(self, messages, **kwargs):
            user = messages[-1]["content"]
            if "<REVISION_MODE>" in user:
                contract = json.loads(user.split("<JSON_CONTRACT>", 1)[1].split("</JSON_CONTRACT>", 1)[0])
                assert "edits" in contract and "passed" not in contract
            return super().chat(messages, **kwargs)
    service = make_service(tmp_path, ContractProvider())
    state = to_review(service)
    service.advance(state.run_id)
    state = service.advance(state.run_id)
    assert state.status == "waiting_approval"


def test_atomic_temp_name_stays_short_for_deep_windows_paths(tmp_path):
    from agent_runtime.service import AgentService
    parent = tmp_path
    while len(str(parent)) < 200:
        parent /= "nested1234"
    parent.mkdir(parents=True)
    target = parent / "revision_audit_12345678.json"
    AgentService._atomic_text(target, "content")
    assert target.read_text(encoding="utf-8") == "content"
    assert not list(parent.glob("*.tmp"))


def test_failed_staging_reuses_validated_model_edits(tmp_path, monkeypatch):
    from test_agent_reliability import RevisionProvider, to_review
    service = make_service(tmp_path, RevisionProvider())
    state = to_review(service)
    service.advance(state.run_id)
    original = service._stage_revision
    def failed(*args, **kwargs):
        raise OSError("staging interrupted")
    monkeypatch.setattr(service, "_stage_revision", failed)
    with pytest.raises(AgentError):
        service.advance(state.run_id)
    attempts = service.get_state(state.run_id).model["budget"]["attempts"]
    monkeypatch.setattr(service, "_stage_revision", original)
    state = service.advance(state.run_id, feedback="retry")
    # Only the final review is called again; the revision itself is reused.
    assert state.model["budget"]["attempts"] == attempts + 1
    assert service.provider.revisions == 1
    assert state.status == "waiting_approval"
