from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from agent_runtime.api import create_app
from agent_runtime.config import load_settings
from agent_runtime.provider import ProviderResponse
from agent_runtime.service import AgentService
from agent_runtime.skills import SkillRegistry
from agent_runtime.tools import ToolResult


class ApiFakeProvider:
    is_offline_stub = True
    def chat(self, messages, *, temperature, max_tokens, json_mode=False):
        return ProviderResponse(
            text='{"reply":"可以。","proposal":null}',
            prompt_hash="api-fake",
            latency_ms=1.0,
            usage={"total_tokens": 3},
            model="fake",
        )


class ApiFakeTools:
    def names(self):
        return ("check_character_names", "title_audit", "word_count", "prose_regression", "duplicate_scan", "build_submission_package")

    def run(self, name, *, project_dir, phase, params=None, store=None):
        return ToolResult(name, True, 0, "ok", "", None)


def test_api_health_and_create_run(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        skills_root=source_root / "skills",
        api_key="",
    )
    client = TestClient(create_app(AgentService(settings)))

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["api_key_configured"] is False

    frontend = client.get("/advanced")
    assert frontend.status_code == 200
    assert "Story Forge" in frontend.text
    assert "id=\"chatInput\"" in frontend.text
    assert "id=\"advanceButton\"" not in frontend.text

    created = client.post("/api/runs", json={"workflow_mode": "advanced", "explore_topics": True, "premise": "一个关于成果归属的反转故事"})
    assert created.status_code == 201
    payload = created.json()
    assert payload["phase"] == "topic"
    assert client.get(f"/api/runs/{payload['run_id']}").status_code == 200


def test_api_chat_conversation_and_memory_search(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        skills_root=source_root / "skills",
        api_key="fake",
    )
    history = settings.story_root / "历史"
    history.mkdir(parents=True)
    (history / "正文.md").write_text("# 历史回执\n\n她用回执追回了被占的成果。", encoding="utf-8")
    service = AgentService(
        settings,
        provider=ApiFakeProvider(),
        registry=SkillRegistry(source_root / "skills"),
        tools=ApiFakeTools(),
    )
    client = TestClient(create_app(service))
    created = client.post("/api/runs", json={"workflow_mode": "advanced", "explore_topics": True, "premise": "成果归属的反转故事"}).json()
    run_id = created["run_id"]
    chatted = client.post(f"/api/runs/{run_id}/chat", json={"message": "请检索回执相关历史"})
    assert chatted.status_code == 200
    assert chatted.json()["message"]["content"] == "可以。"
    assert len(client.get(f"/api/runs/{run_id}/conversation").json()["messages"]) == 2
    searched = client.get(f"/api/runs/{run_id}/memory/search", params={"query": "回执"})
    assert searched.status_code == 200
    assert searched.json()["hits"]
