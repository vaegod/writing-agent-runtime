from __future__ import annotations

import json
from dataclasses import replace
import importlib.util
import math
import time
from pathlib import Path

from agent_runtime.config import load_settings
from agent_runtime.formatting import normalize_draft_section, normalize_submission_body
from agent_runtime.provider import EmbeddingResponse, ProviderResponse
from agent_runtime.service import (
    AgentError,
    AgentService,
    _chat_command_intent,
    _fast_chat_reply,
    _sanitize_chat_proposal,
    _stage_prompt_from_command,
)
from agent_runtime.skills import SkillRegistry
from agent_runtime.tools import ToolResult


class FakeProvider:
    is_offline_stub = True
    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []
        self.section = 0
        self.embedding_calls = 0

    def chat(self, messages, *, temperature, max_tokens, json_mode=False):
        self.calls.append(messages)
        user = messages[-1]["content"]
        if "<CHAT_MODE>" in user:
            payload = {
                "reply": "可以把冲突再压到第一屏，并保留主角的主动选择。",
                "proposal": {
                    "artifact_key": "topic_candidates",
                    "content": "# 选题候选\n\n主角发现自己的成果被公开署名。",
                    "data": {"candidates": [{"title": "追回署名", "premise": "成果被占后公开追回"}], "selected_index": 0},
                },
            }
        elif "<PHASE>topic</PHASE>" in user:
            payload = {"candidates": [{"title": "回执反击", "premise": "主角追回被夺成果"}], "selected_index": 0}
        elif "<PHASE>package</PHASE>" in user:
            payload = {"clean_title": "他们拿走我的成果，我让他们当场归还", "lead": ("导师拿走我的成果，我没有当场争辩，而是把原始文件、提交记录和会议回执逐一整理。所有人都等着我签字认下这份转让，可我先把最后一页翻到桌面中央。那上面写着，成果和后续权益一并转让。只要我落笔，做了两年的项目就会换成别人的名字。这一次，我决定让每一条记录都回到真正的来源。" * 2)[:250], "alternatives": ["成果被抢后我不再沉默"]}
        elif "<PHASE>setting</PHASE>" in user:
            payload = {"setting_markdown": "# 设定\n\n主角用证据追回成果。", "character_names": ["林晚"]}
        elif "<PHASE>outline</PHASE>" in user:
            payload = {"outline_markdown": "# 大纲\n\n1\n主角发现成果被占。\n\n2\n主角公开提交证据。", "section_count": 2}
        elif "<PHASE>draft</PHASE>" in user:
            self.section += 1
            payload = {"section_number": self.section, "content": f"林晚完成第{self.section}节行动。", "is_final": self.section >= 2}
        elif "<PHASE>review</PHASE>" in user:
            payload = {"passed": True, "summary": "结构完整。", "issues": [], "revision_plan": []}
        else:
            raise AssertionError(user)
        return ProviderResponse(
            text=json.dumps(payload, ensure_ascii=False),
            prompt_hash="fake-prompt",
            latency_ms=1.0,
            usage={"total_tokens": 10},
            model="fake-qwen",
        )

    def embed(self, texts):
        self.embedding_calls += 1
        vectors = []
        for text in texts:
            values = [0.0] * 8
            for index, char in enumerate(text):
                values[index % 8] += math.sin((ord(char) + 1) * (index + 1))
            vectors.append(values)
        return EmbeddingResponse(vectors=vectors, latency_ms=1.0, usage={"total_tokens": 5}, model="fake-embedding")


class FakeTools:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def names(self) -> tuple[str, ...]:
        return ("check_character_names", "title_audit", "word_count", "prose_regression", "duplicate_scan", "build_submission_package")

    def run(self, name: str, *, project_dir: Path, phase: str, params=None, store=None) -> ToolResult:
        self.calls.append(name)
        return ToolResult(name, True, 0, "ok", "", None)


class FlakyTools(FakeTools):
    def __init__(self) -> None:
        super().__init__()
        self.fail_once = True

    def run(self, name: str, *, project_dir: Path, phase: str, params=None, store=None) -> ToolResult:
        if name == "check_character_names" and self.fail_once:
            self.fail_once = False
            self.calls.append(name)
            return ToolResult(name, False, 1, "", "temporary tool failure", None)
        return super().run(name, project_dir=project_dir, phase=phase, params=params, store=store)


class SettingProposalProvider(FakeProvider):
    def chat(self, messages, *, temperature, max_tokens, json_mode=False):
        if "<COLLIDING_NAMES>" in messages[-1]["content"]:
            return ProviderResponse(
                text=json.dumps(
                    {"setting_markdown": "修复后的方案", "character_names": ["沈知微"]},
                    ensure_ascii=False,
                ),
                prompt_hash="setting-repair",
                latency_ms=1.0,
                usage={"total_tokens": 8},
                model="fake-qwen",
            )
        if "<CHAT_MODE>" in messages[-1]["content"]:
            return ProviderResponse(
                text=json.dumps(
                    {
                        "reply": "这是一个设定方案。",
                        "proposal": {
                            "artifact_key": "setting",
                            "content": "# 设定\n\n完整方案",
                            "data": {"setting_markdown": "完整方案", "character_names": ["林晚"]},
                        },
                    },
                    ensure_ascii=False,
                ),
                prompt_hash="setting-chat",
                latency_ms=1.0,
                usage={"total_tokens": 10},
                model="fake-qwen",
            )
        return super().chat(messages, temperature=temperature, max_tokens=max_tokens, json_mode=json_mode)


class CollisionTools(FakeTools):
    def __init__(self) -> None:
        super().__init__()
        self.name_check_calls = 0

    def run(self, name, *, project_dir, phase, params=None, store=None):
        if name == "check_character_names":
            self.name_check_calls += 1
            self.calls.append(name)
            if self.name_check_calls == 1:
                return ToolResult(name, False, 2, "COLLISION: 林晚\n", "", None)
        return super().run(name, project_dir=project_dir, phase=phase, params=params, store=store)


def test_full_agent_lifecycle_with_fake_provider(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        api_key="fake-key",
    )
    provider = FakeProvider()
    service = AgentService(
        settings,
        provider=provider,
        registry=SkillRegistry(source_root / "skills"),
        tools=FakeTools(),
    )

    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="导师抢走我的论文成果", genre_hint="论文")
    assert state.phase == "topic"
    state = service.advance(state.run_id, prompt="先强化主角的主动选择")
    assert "先强化主角的主动选择" in provider.calls[-1][-1]["content"]
    assert state.phase == "package"
    state = service.advance(state.run_id)
    assert state.phase == "setting"
    state = service.advance(state.run_id)
    assert state.phase == "outline"
    assert state.status == "created"
    state = service.advance(state.run_id)
    assert state.status == "waiting_approval"
    assert not (Path(state.project_dir) / "正文.md").exists()

    state = service.approve(state.run_id, checkpoint="outline", decision="approve")
    state = service.advance(state.run_id)
    state = service.advance(state.run_id)
    assert state.phase == "review"
    state = service.advance(state.run_id)
    assert state.phase == "submission"
    assert state.status == "waiting_approval"
    assert not (Path(state.project_dir) / "投稿包.md").exists()

    state = service.approve(
        state.run_id,
        checkpoint="final_submission",
        decision="approve",
        auto_advance=True,
    )
    assert state.status == "completed"
    assert "build_submission_package" in service.tools.calls
    post_completion = service.chat(state.run_id, "请总结这篇成稿的核心冲突，不要修改文件")
    assert post_completion["message"]["role"] == "assistant"


def test_revise_checkpoint_returns_to_outline(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(load_settings(source_root), workspace_root=tmp_path, story_root=tmp_path / "短篇", memory_index_dir=tmp_path / ".agent_memory", api_key="fake")
    service = AgentService(settings, provider=FakeProvider(), registry=SkillRegistry(source_root / "skills"), tools=FakeTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="一个需要反转的故事")
    for _ in range(4):
        state = service.advance(state.run_id)
    assert state.status == "waiting_approval"
    state = service.approve(state.run_id, checkpoint="outline", decision="revise", feedback="压缩第二节")
    assert state.phase == "outline"
    assert state.status == "created"


def test_blocked_tool_retry_does_not_call_model_again(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(load_settings(source_root), workspace_root=tmp_path, story_root=tmp_path / "短篇", memory_index_dir=tmp_path / ".agent_memory", api_key="fake")
    provider = FakeProvider()
    service = AgentService(settings, provider=provider, registry=SkillRegistry(source_root / "skills"), tools=FlakyTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="一个需要重试工具的故事")
    service.advance(state.run_id)
    service.advance(state.run_id)
    try:
        service.advance(state.run_id)
    except AgentError:
        pass
    state = service.get_state(state.run_id)
    assert state.status == "blocked" and state.phase == "setting"
    call_count = len(provider.calls)
    state = service.advance(state.run_id, feedback="重试角色名检查")
    assert state.phase == "outline" and state.status == "created"
    assert len(provider.calls) == call_count


def test_stage_chat_persists_memory_and_adoptable_result(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(load_settings(source_root), workspace_root=tmp_path, story_root=tmp_path / "短篇", memory_index_dir=tmp_path / ".agent_memory", memory_auto_index=True, api_key="fake")
    history_dir = settings.story_root / "历史故事"
    history_dir.mkdir(parents=True)
    (history_dir / "设定.md").write_text("# 嫁妆清算\n\n她在婚礼前查清了被挪走的嫁妆。", encoding="utf-8")
    service = AgentService(
        settings,
        provider=FakeProvider(),
        registry=SkillRegistry(source_root / "skills"),
        tools=FakeTools(),
    )

    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="婚礼前追回被挪走的嫁妆", genre_hint="婚恋")
    result = service.chat(state.run_id, "检索以前类似的嫁妆冲突，并给我一个更强的选题")
    assert result["message"]["role"] == "assistant"
    assert result["message"]["proposal"]["artifact_key"] == "topic_candidates"
    assert result["memory_hits"]
    assert result["memory_mode"] == "hybrid"
    conversation = service.get_conversation(state.run_id)
    assert len(conversation["messages"]) == 2

    applied = service.apply_chat_message(state.run_id, result["message"]["id"])
    assert applied["message"]["applied_at"]
    refreshed = service.get_state(state.run_id)
    assert refreshed.artifacts["topic_candidates"]
    assert "公开署名" in (Path(refreshed.project_dir) / refreshed.artifacts["topic_candidates"]).read_text(encoding="utf-8")

    call_count = len(service.provider.calls)
    advanced = service.advance(state.run_id)
    assert advanced.phase == "package"
    assert len(service.provider.calls) == call_count


def test_memory_search_excludes_current_run(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(load_settings(source_root), workspace_root=tmp_path, story_root=tmp_path / "短篇", memory_index_dir=tmp_path / ".agent_memory", memory_auto_index=True, api_key="fake")
    service = AgentService(settings, provider=FakeProvider(), registry=SkillRegistry(source_root / "skills"), tools=FakeTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="当前故事的特殊关键词")
    current = Path(state.project_dir) / "设定.md"
    current.write_text("# 特殊关键词\n\n当前草稿不应被检索。", encoding="utf-8")
    historical = settings.story_root / "旧故事"
    historical.mkdir(parents=True)
    (historical / "正文.md").write_text("# 历史结果\n\n特殊关键词曾经出现在旧故事里。", encoding="utf-8")
    searched = service.search_memory(state.run_id, "特殊关键词")
    assert searched["mode"] == "hybrid"
    hits = searched["hits"]
    assert hits and all(str(Path(state.project_dir)) not in hit["path"] for hit in hits)


def test_faiss_memory_index_is_incremental(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        api_key="fake",
    )
    history = settings.story_root / "历史"
    history.mkdir(parents=True)
    source_file = history / "正文.md"
    source_file.write_text("# 第一版\n\n这是第一版证据链。", encoding="utf-8")
    service = AgentService(settings, provider=FakeProvider(), registry=SkillRegistry(source_root / "skills"), tools=FakeTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="测试索引")

    first = service.rebuild_memory(state.run_id)
    assert first["added"] > 0 and first["removed"] == 0
    second = service.rebuild_memory(state.run_id)
    assert second["added"] == 0 and second["removed"] == 0
    source_file.write_text("# 第二版\n\n这是第二版反转链。", encoding="utf-8")
    third = service.rebuild_memory(state.run_id)
    assert third["added"] > 0 and third["removed"] > 0


def test_stage_does_not_block_on_first_full_index(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        memory_auto_index=False,
        api_key="fake",
    )
    history = settings.story_root / "历史"
    history.mkdir(parents=True)
    (history / "正文.md").write_text("# 历史材料\n\n关键词会命中词法检索。", encoding="utf-8")
    provider = FakeProvider()
    service = AgentService(settings, provider=provider, registry=SkillRegistry(source_root / "skills"), tools=FakeTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="关键词故事")
    result = service.chat(state.run_id, "请给我一个版本")
    assert result["memory_mode"] == "lexical_index_pending"
    assert provider.embedding_calls == 0


def test_setting_proposal_alias_is_normalized() -> None:
    proposal, error = _sanitize_chat_proposal(
        {
            "artifact_key": "setting",
            "content": "setting",
            "data": {"setting_mark": "# 设定\n\n完整方案", "character_names": ["林晚"]},
        },
        "setting",
    )
    assert error is None
    assert proposal and proposal["content"].startswith("# 设定")
    assert proposal["data"]["setting_markdown"].startswith("# 设定")


def test_failed_chat_adoption_rolls_back_artifact_pointer(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        api_key="fake",
    )
    provider = SettingProposalProvider()
    service = AgentService(
        settings,
        provider=provider,
        registry=SkillRegistry(source_root / "skills"),
        tools=FlakyTools(),
    )
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="一个需要校验角色名的故事")
    service.advance(state.run_id)
    service.advance(state.run_id)
    assert service.get_state(state.run_id).phase == "setting"
    result = service.chat(state.run_id, "请给出设定方案")
    try:
        service.apply_chat_message(state.run_id, result["message"]["id"])
    except Exception as exc:
        assert "check_character_names" in str(exc)
    else:  # pragma: no cover - defensive assertion for the flaky tool.
        raise AssertionError("expected character name validation to fail")
    refreshed = service.get_state(state.run_id)
    assert "setting" not in refreshed.artifacts


def test_character_collision_is_repaired_before_adoption(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        api_key="fake",
    )
    tools = CollisionTools()
    service = AgentService(
        settings,
        provider=SettingProposalProvider(),
        registry=SkillRegistry(source_root / "skills"),
        tools=tools,
    )
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="一个需要自动修复重名角色的故事")
    service.advance(state.run_id)
    service.advance(state.run_id)
    result = service.chat(state.run_id, "请给出设定方案")
    applied = service.apply_chat_message(state.run_id, result["message"]["id"])
    assert applied["message"]["auto_repair"]["collisions"] == ["林晚"]
    assert tools.name_check_calls == 2
    refreshed = service.get_state(state.run_id)
    setting_path = Path(refreshed.project_dir) / refreshed.artifacts["setting"]
    assert refreshed.input["character_names"] == ["沈知微"]
    assert "修复后的方案" in setting_path.read_text(encoding="utf-8")


def test_chat_command_advances_without_stage_button(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        api_key="fake",
    )
    service = AgentService(settings, provider=FakeProvider(), registry=SkillRegistry(source_root / "skills"), tools=FakeTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="一个需要直接聊天推进的故事")
    result = service.chat(state.run_id, "继续")
    assert result["action"]["type"] == "advance"
    assert result["run"]["phase"] == "outline"
    assert result["run"]["stage"] == "planning"
    assert result["run"]["status"] == "waiting_approval"


def test_execution_confirmation_approves_final_submission_without_model_repeat(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        memory_background_index=False,
        memory_auto_index=False,
        api_key="fake",
    )
    provider = FakeProvider()
    service = AgentService(settings, provider=provider, registry=SkillRegistry(source_root / "skills"), tools=FakeTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="一个需要直接执行投稿包脚本的故事")
    for _ in range(4):
        state = service.advance(state.run_id)
    assert state.status == "waiting_approval" and state.phase == "outline"
    state = service.approve(state.run_id, checkpoint="outline", decision="approve")
    while state.status != "waiting_approval":
        state = service.advance(state.run_id)
    assert state.phase == "submission"
    calls_before = len(provider.calls)
    result = service.chat(state.run_id, "是的，立即运行")
    assert result["action"]["type"] == "advance"
    assert service.get_state(state.run_id).status == "completed"
    assert len(provider.calls) == calls_before


def test_chat_command_detection_avoids_accidental_advance() -> None:
    assert _chat_command_intent("继续") == ("advance", False)
    assert _chat_command_intent("采用并进入下一阶段") == ("advance", True)
    assert _chat_command_intent("立即执行") == ("advance", False)
    assert _chat_command_intent("好，立即执行脚本") == ("advance", False)
    assert _chat_command_intent("是的，立即运行") == ("advance", False)
    assert _chat_command_intent("你来执行吧") == ("advance", False)
    assert _chat_command_intent("帮我执行一下") == ("advance", False)
    assert _chat_command_intent("确认生成投稿包") == ("advance", False)
    assert _chat_command_intent("不要立即执行") is None
    assert _chat_command_intent("继续，下一节加强冲突") == ("advance", False)
    assert _stage_prompt_from_command("继续，下一节加强冲突") == "下一节加强冲突"
    assert _stage_prompt_from_command("继续讨论这个标题") == ""


def test_fast_chat_reply_handles_identity_without_model_call(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        memory_background_index=False,
        memory_auto_index=False,
        api_key="fake",
    )
    provider = FakeProvider()
    service = AgentService(settings, provider=provider, registry=SkillRegistry(source_root / "skills"), tools=FakeTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="测试轻量对话")
    result = service.chat(state.run_id, "你是谁")
    assert result["memory_mode"] == "local_fast_path"
    assert "Story Forge" in result["message"]["content"]
    assert not provider.calls
    assert _fast_chat_reply("你是谁", state)


def test_duplicate_scan_detects_repeated_sections(tmp_path: Path) -> None:
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "detect-duplicate-content.py"
    spec = importlib.util.spec_from_file_location("duplicate_scan", script_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repeated = "同一段冲突发生了，顾宴洲把我赶出家门。" * 30
    body = tmp_path / "正文.md"
    body.write_text(f"1\n{repeated}\n2\n{repeated}\n", encoding="utf-8")
    report = module.scan(body)
    assert report["passed"] is False
    assert report["duplicate_pairs"]
    assert _chat_command_intent("好，继续推进，直到写完") == ("bulk_advance", False)
    assert _chat_command_intent("继续讨论这个标题") is None


def test_bulk_chat_command_runs_until_approval_checkpoint(tmp_path: Path) -> None:
    source_root = Path(__file__).resolve().parents[1]
    settings = replace(
        load_settings(source_root),
        workspace_root=tmp_path,
        story_root=tmp_path / "短篇",
        memory_index_dir=tmp_path / ".agent_memory",
        api_key="fake",
    )
    service = AgentService(settings, provider=FakeProvider(), registry=SkillRegistry(source_root / "skills"), tools=FakeTools())
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise="一个需要连续推进的故事")
    result = service.chat(state.run_id, "好，继续推进，直到写完")
    assert result["action"]["status"] == "running"
    for _ in range(100):
        final = service.get_state(state.run_id)
        if final.status == "waiting_approval":
            break
        time.sleep(0.01)
    assert final.phase == "outline"
    assert final.status == "waiting_approval"


def test_body_format_normalization_removes_planning_and_duplicate_markers() -> None:
    raw = """1
# 正文重写方案

## 执行计划

2
第一段正文。

3
第3节：第二段正文。

3
第二段正文继续。
"""
    normalized = normalize_submission_body(raw)
    assert normalized == "1\n第一段正文。\n2\n第二段正文继续。\n"
    assert "重写方案" not in normalized
    assert "\n\n" not in normalized


def test_draft_section_normalization_extracts_story_from_full_model_reply() -> None:
    raw = """# 正文重写方案
## 执行计划
**正文创作即刻开始**
1
第一节真正正文。
2
第二节正文。
"""
    assert normalize_draft_section(raw, 1) == "第一节真正正文。"
