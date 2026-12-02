import json
import socket
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_runtime.api import create_app
from agent_runtime.config import load_settings
from agent_runtime.evaluation import run_evaluation
from agent_runtime.formatting import normalize_submission_body
from agent_runtime.memory import WorkspaceMemory
from agent_runtime.offline_validation import validate_body
from agent_runtime.provider import ProviderError, SiliconFlowProvider
from agent_runtime.service import AgentError, AgentService


def offline_service(tmp_path):
    root = Path(__file__).resolve().parents[1]
    settings = replace(load_settings(root), workspace_root=tmp_path, story_root=tmp_path / "stories",
                       memory_index_dir=tmp_path / "index", offline=True, api_key="fake")
    return AgentService(settings)


def test_native_generation_embedding_and_cached_client_are_blocked(tmp_path):
    service = offline_service(tmp_path)
    provider = SiliconFlowProvider(service.settings)
    provider._client = object()  # Even an existing client must not bypass offline mode.
    with pytest.raises(ProviderError, match="Offline"):
        provider.chat([], temperature=0, max_tokens=10)
    with pytest.raises(ProviderError, match="Offline"):
        provider.embed(["text"])
    with pytest.raises(ProviderError, match="Offline"):
        _ = provider.client


def test_offline_flag_is_persistent_and_detected_on_existing_settings(tmp_path):
    settings = replace(load_settings(tmp_path), offline=False)
    assert not settings.remote_calls_disabled
    (tmp_path / ".agent_offline").write_text("disabled", encoding="utf-8")
    assert settings.remote_calls_disabled
    assert load_settings(tmp_path).offline


def test_offline_generation_does_not_deduct_budget(tmp_path):
    service = offline_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="test")
    assert service.ensure_memory_index_background() is False
    with pytest.raises(AgentError, match="Offline"):
        service.advance(state.run_id)
    assert service.get_state(state.run_id).model["budget"]["attempts"] == 0


def test_offline_retrieval_is_lexical_without_embedding(tmp_path):
    service = offline_service(tmp_path)
    history = service.settings.story_root / "history"
    history.mkdir()
    (history / "body.md").write_text("顾岑寻找错投的信件。", encoding="utf-8")
    state = service.create_run(workflow_mode="advanced", premise="test")
    result = service.search_memory(state.run_id, "信件")
    assert result["mode"] == "lexical_offline" and result["hits"]
    with pytest.raises(AgentError, match="Offline"):
        service.rebuild_memory(state.run_id)


def test_local_checks_preserve_prose_status_and_budget(tmp_path):
    service = offline_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="test")
    _, store = service.repository.find(state.run_id)
    body = "1\n顾岑在邮局检查信件。\n2\n夏棠指认了收信人的门牌。\n"
    service._set_artifact(state, store, "body", "body.md", body)
    state.input["outline"] = {"section_count": 2}
    store.save(state)
    report = service.offline_check(state.run_id)
    after = service.get_state(state.run_id)
    assert report["passed"] and report["model_calls"] == 0
    assert service._artifact_text(after, "body") == body
    assert after.status == state.status and after.model["budget"]["attempts"] == 0


def test_api_shows_offline_and_provides_local_check(tmp_path):
    service = offline_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="test")
    _, store = service.repository.find(state.run_id)
    service._set_artifact(state, store, "body", "body.md", "1\n这是离线检查样本。\n")
    with TestClient(create_app(service)) as client:
        health = client.get("/api/health").json()
        assert health["offline"] and health["memory"]["semantic_enabled"] is False
        response = client.post(f"/api/runs/{state.run_id}/offline-check")
        assert response.status_code == 200 and response.json()["model_calls"] == 0


def test_live_evaluation_is_rejected_before_creating_outputs(tmp_path, monkeypatch):
    import agent_runtime.evaluation as evaluation
    monkeypatch.setattr(evaluation, "load_settings", lambda: replace(load_settings(tmp_path), offline=True))
    with pytest.raises(ValueError, match="Offline"):
        run_evaluation([], tmp_path / "forbidden", live=True)
    assert not (tmp_path / "forbidden").exists()


def test_formatting_keeps_narrative_that_mentions_planning_words():
    raw = "1\n妈妈说，那张执行计划不是我的。\n2\n执行计划压在书下，我把它递给同事。\n"
    normalized = normalize_submission_body(raw)
    assert "妈妈说，那张执行计划不是我的。" in normalized
    assert "执行计划压在书下，我把它递给同事。" in normalized


def test_local_validator_rejects_empty_missing_and_repeated_sections():
    assert validate_body("")["passed"] is False
    assert validate_body("2\n正文。\n")["passed"] is False
    assert validate_body("1\n正文。\n1\n另外正文。\n")["passed"] is False
    sentence = "她把原始文件和提交记录逐一摆在桌面上等待所有人核验。"
    report = validate_body("1\n" + sentence * 2)
    assert report["passed"] is False and report["duplicates"]["repeated_sentences"]


def test_history_retrieval_uses_active_versions_only(tmp_path):
    memory = WorkspaceMemory(tmp_path / "stories")
    project = tmp_path / "stories" / "history"
    (project / ".agent").mkdir(parents=True)
    (project / "old.md").write_text("旧版本只谈鲸鱼。", encoding="utf-8")
    (project / "new.md").write_text("新版本只谈信件。", encoding="utf-8")
    (project / ".agent" / "state.json").write_text(json.dumps({"artifacts": {"body": "new.md"}}), encoding="utf-8")
    assert not memory.search("鲸鱼")
    assert memory.search("信件")[0].path.endswith("new.md")


def test_external_network_tripwire_blocks_cloud_host_without_dns():
    with pytest.raises(AssertionError, match="external"):
        socket.create_connection(("api.siliconflow.cn", 443), timeout=.1)
