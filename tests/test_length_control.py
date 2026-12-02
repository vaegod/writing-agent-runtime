from pathlib import Path

from test_agent_reliability import make_service


def test_target_is_injected_into_each_draft_section_prompt(tmp_path):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="test", target_chars=1200)
    service.advance_stage(state.run_id)
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    service.advance(state.run_id)
    prompt = service.provider.calls[-1][-1]["content"]
    assert "total story target 1200" in prompt and "approximately 600" in prompt


def test_underlength_draft_cannot_enter_export_approval(tmp_path):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="test", target_chars=1200)
    service.advance_stage(state.run_id)
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    service.advance(state.run_id)
    service.advance(state.run_id)
    calls = len(service.provider.calls)
    state = service.advance(state.run_id)
    assert state.phase == "review" and state.status == "created"
    assert state.input["length_check"]["passed"] is False
    assert "target 1200" in state.input["revision_requested"]
    assert len(service.provider.calls) == calls  # Deterministic length check.
    assert not any(c["name"] == "final_submission" for c in state.checkpoints)


def test_budget_api_keeps_spent_attempts_when_limits_change(tmp_path):
    from fastapi.testclient import TestClient
    from agent_runtime.api import create_app
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="test")
    service.advance(state.run_id)
    with TestClient(create_app(service)) as client:
        response = client.put(f"/api/runs/{state.run_id}/budget", json={"max_calls": 100, "max_tokens": 3000000})
        assert response.status_code == 200
        assert response.json()["model"]["budget"]["attempts"] == 1
