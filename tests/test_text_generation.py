import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_runtime.api import create_app
from agent_runtime.provider import ProviderResponse, ProviderError
from agent_runtime.service import AgentError
from agent_runtime.simple_workflow import numbered_blocks
from agent_runtime.text_generation import END_MARKER, join_continuation, split_output
from test_simple_workflow import CoreProvider, service_for, written


class SequenceProvider(CoreProvider):
    def __init__(self, replies):
        super().__init__()
        self.replies = list(replies)
        self.parameters = []

    def chat(self, messages, **kwargs):
        if kwargs.get("json_mode"):
            return super().chat(messages, **kwargs)
        self.calls.append(messages)
        self.parameters.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def reply(text, reason="stop", tokens=30):
    return ProviderResponse(text, "test", 1,
        {"completion_tokens": tokens, "total_tokens": tokens + 10}, "fixture", reason)


def ready(service):
    state = service.create_run(premise="交接钥匙", chapter_count=3)
    state = service.advance_stage(state.run_id)
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    return service.advance_stage(state.run_id)  # Chapter one is durable.


def test_cutoff_continues_second_chapter_without_touching_first(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = service._artifact_text(state, "body")
    first = "我接过那把磨旧的钥匙，把它"
    provider = SequenceProvider([reply(first, "length"), reply("放进口袋。\n" + END_MARKER)])
    service.provider = provider
    done = service.advance_stage(state.run_id)
    body = service._artifact_text(done, "body")
    assert numbered_blocks(body)[1] == numbered_blocks(before)[1]
    assert "我接过那把磨旧的钥匙，把它放进口袋。" in body
    assert END_MARKER not in body and done.draft["next_section"] == 3
    assert len(provider.calls) == 2
    assert all(p["json_mode"] is False for p in provider.parameters)
    assert first in provider.calls[1][-1]["content"]
    assert not done.input.get("simple_text_pending")
    assert done.model["responses"][-2]["finish_reason"] == "length"


def test_budget_exhaustion_keeps_partial_and_new_worker_resumes(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = service._artifact_text(state, "body")
    service.set_budget(state.run_id, 3, 2_000_000)
    service.provider = SequenceProvider([reply("我把钥匙握在手里，", "length")])
    with pytest.raises(AgentError, match="budget"):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    assert blocked.input["simple_text_pending"]["text"] == "我把钥匙握在手里，"
    assert blocked.draft["next_section"] == 2 and service._artifact_text(blocked, "body") == before
    replacement = service_for(tmp_path)
    replacement.set_budget(state.run_id, 5, 2_000_000)
    replacement.provider = SequenceProvider([reply("走到了门口。\n" + END_MARKER)])
    resumed = replacement.advance_stage(state.run_id, feedback="重试当前步骤")
    assert resumed.draft["next_section"] == 3
    assert "我把钥匙握在手里，走到了门口。" in replacement._artifact_text(resumed, "body")
    assert len(replacement.provider.calls) == 1


def test_three_request_bound_can_be_continued_explicitly(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = service._artifact_text(state, "body")
    service.provider = SequenceProvider([reply("我把钥匙交给她。", "length"),
        reply("她把门打开。", "length"), reply("我走了进去。", "length")])
    with pytest.raises(AgentError, match="最多自动请求3段"):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    assert blocked.input["simple_text_pending"]["segments"] == 3
    assert service._artifact_text(blocked, "body") == before
    service.provider = SequenceProvider([reply("我终于拿到了那张货单。\n" + END_MARKER)])
    done = service.advance_stage(state.run_id, feedback="重试当前步骤")
    assert "我把钥匙交给她。" in service._artifact_text(done, "body")
    assert done.draft["next_section"] == 3


def test_finish_length_never_commits_even_when_end_marker_is_present(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = service._artifact_text(state, "body")
    service.provider = SequenceProvider([reply("我关上了门。\n" + END_MARKER, "length"), ProviderError("transport stopped")])
    with pytest.raises(AgentError, match="transport"):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    assert service._artifact_text(blocked, "body") == before
    assert not blocked.input["simple_text_pending"]["complete"]


def test_plain_text_quotes_backslashes_and_newlines_need_no_json_repair(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    text = '我说："把钥匙还给我。"\n她指着纸上的 C:\\临时目录，笑了。'
    service.provider = SequenceProvider([reply(text + "\n" + END_MARKER)])
    done = service.advance_stage(state.run_id)
    assert text in service._artifact_text(done, "body")
    assert len(service.provider.calls) == 1


def test_duplicate_continuation_is_not_silently_committed(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    sentence = "我把那把唯一的钥匙交还给了她。"
    service.provider = SequenceProvider([reply(sentence, "length"), reply(sentence, "length")])
    with pytest.raises(AgentError, match="没有产生新正文"):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    assert blocked.input["simple_text_pending"]["text"] == sentence
    assert blocked.draft["next_section"] == 2
    assert join_continuation(sentence, sentence + "她走出了门。") == sentence + "她走出了门。"


def test_partial_rewrite_is_scoped_and_discard_keeps_original(tmp_path):
    service = service_for(tmp_path)
    state = written(service)
    before = service._artifact_text(state, "body")
    service.provider = SequenceProvider([reply("我接过钥匙，", "length"), ProviderError("network")])
    with pytest.raises(AgentError, match="network"):
        service.propose_chapter_rewrite(state.run_id, 2, "明确交接", state.revision)
    blocked, _ = service.repository.find(state.run_id)
    assert service._artifact_text(blocked, "body") == before
    assert not blocked.input["simple_candidates"]
    client = TestClient(create_app(service))
    assert client.post(f"/api/runs/{state.run_id}/discard-partial", json={"expected_revision":0}).status_code == 409
    result = client.post(f"/api/runs/{state.run_id}/discard-partial", json={"expected_revision":blocked.revision})
    assert result.status_code == 200 and not result.json()["input"].get("simple_text_pending")
    assert service._artifact_text(service.repository.find(state.run_id)[0], "body") == before


def test_rewrite_continuation_becomes_candidate_only_until_adopted(tmp_path):
    service = service_for(tmp_path)
    state = written(service)
    before = service._artifact_text(state, "body")
    service.provider = SequenceProvider([reply("我接过那把钥匙，", "length"), ProviderError("network")])
    with pytest.raises(AgentError):
        service.propose_chapter_rewrite(state.run_id, 2, "明确交接", state.revision)
    blocked, _ = service.repository.find(state.run_id)
    service.provider = SequenceProvider([reply("把交接时间写在了表上。\n" + END_MARKER)])
    with pytest.raises(AgentError, match="修改要求已变化"):
        service.propose_chapter_rewrite(state.run_id, 2, "换个故事", blocked.revision)
    blocked, _ = service.repository.find(state.run_id)
    result = service.propose_chapter_rewrite(state.run_id, 2, "明确交接", blocked.revision)
    assert result["candidate"]["content"] == "我接过那把钥匙，把交接时间写在了表上。"
    assert service._artifact_text(service.repository.find(state.run_id)[0], "body") == before
    assert len(service.provider.calls) == 1


def test_changed_story_cannot_accept_saved_partial(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    service.provider = SequenceProvider([reply("我接过钥匙，", "length"), ProviderError("network")])
    with pytest.raises(AgentError):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    body_path = service._artifact_path(blocked, "body")
    body_path.write_text("1\n作者手工修改的正文。\n", encoding="utf-8")
    service.provider = SequenceProvider([])
    with pytest.raises(AgentError, match="故事或修改要求已变化"):
        service.advance_stage(state.run_id, feedback="重试当前步骤")
    assert body_path.read_text(encoding="utf-8") == "1\n作者手工修改的正文。\n"
    assert not service.provider.calls


def test_missing_finish_reason_uses_usage_limit_and_preserves_text(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    service.provider = SequenceProvider([reply("我握着那把钥匙，", None, 4096),
        reply("走出了走廊。\n" + END_MARKER)])
    done = service.advance_stage(state.run_id)
    assert done.draft["next_section"] == 3
    assert "我握着那把钥匙，走出了走廊。" in service._artifact_text(done, "body")
    assert len(service.provider.calls) == 2


def test_cutoff_inside_end_marker_never_leaks_marker_into_body(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    assert split_output("我关上了门。\n<<<CHAPTER_") == ("我关上了门。", False)
    service.provider = SequenceProvider([reply("我关上了门。\n<<<CHAPTER_", "length"), reply(END_MARKER)])
    done = service.advance_stage(state.run_id)
    assert "我关上了门。" in service._artifact_text(done, "body")
    assert "<<<" not in service._artifact_text(done, "body")


def test_completed_text_replays_after_process_interrupt_without_model_call(tmp_path, monkeypatch):
    service = service_for(tmp_path)
    state = ready(service)
    original = service._simple_prose

    def crash_after_durable_text(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("process interrupted")

    monkeypatch.setattr(service, "_simple_prose", crash_after_durable_text)
    with pytest.raises(AgentError, match="process interrupted"):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    assert blocked.input["simple_text_pending"]["complete"]
    replacement = service_for(tmp_path)
    replacement.provider = SequenceProvider([])
    done = replacement.advance_stage(state.run_id, feedback="重试当前步骤")
    assert done.draft["next_section"] == 3 and not replacement.provider.calls


def test_truncated_outline_is_not_accepted_even_if_json_is_parseable(tmp_path):
    service = service_for(tmp_path)
    state = service.create_run(premise="钥匙", chapter_count=1)
    data = {"title":"钥匙", "setting_markdown":"第一人称", "character_names":[],
        "sections":[{"number":1,"title":"归还","goal":"归还钥匙"}]}
    service.provider.chat = lambda *args, **kwargs: reply(json.dumps(data, ensure_ascii=False), "length")
    with pytest.raises(AgentError, match="结构信息"):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    assert blocked.status == "blocked" and not blocked.artifacts
