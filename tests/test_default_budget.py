import json
from dataclasses import replace

import pytest

from agent_runtime.default_budget import automatic_call_limit
from agent_runtime.provider import ProviderError
from agent_runtime.service import AgentError
from agent_runtime.text_generation import END_MARKER
from test_simple_workflow import service_for
from test_text_generation import ready, SequenceProvider, reply


def test_new_twelve_chapter_task_receives_bounded_automatic_budget(tmp_path):
    service = service_for(tmp_path)
    state = service.create_run(premise="钥匙", chapter_count=12, target_chars=12000)
    assert state.model["budget"]["max_calls"] == 40
    assert state.model["budget"]["source"] == "automatic"
    assert not service.provider.calls
    assert automatic_call_limit(replace(service.settings, run_max_calls=25), 12) == 25


def test_plan_growth_updates_default_but_preserves_spent_usage(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = dict(state.model["budget"])
    changed = service.resize_chapter_plan(state.run_id, 12, 12000, "", state.revision)
    assert changed.model["budget"]["max_calls"] == 40
    assert changed.model["budget"]["attempts"] == before["attempts"]
    assert changed.model["budget"]["charged_tokens"] == before["charged_tokens"]


def test_manual_limit_is_never_raised_when_chapters_grow(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    state = service.set_budget(state.run_id, 5, 2000000)
    changed = service.resize_chapter_plan(state.run_id, 12, 12000, "", state.revision)
    assert changed.model["budget"]["max_calls"] == 5
    assert changed.model["budget"]["source"] == "manual"


def test_legacy_default_can_be_refreshed_without_generation_or_body_change(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = service._artifact_text(state, "body")
    state, store = service.repository.find(state.run_id)
    state.input["chapter_count"] = 12
    state.model["budget"].pop("source", None)
    state.model["budget"].update(max_calls=20, attempts=20)
    state.status = "blocked"
    state.errors.append({"message":"Generation call budget exhausted; increase the task budget to continue"})
    store.save(state)
    calls = len(service.provider.calls)
    resumed = service.refresh_automatic_budget(state.run_id)
    assert resumed.status == "created" and resumed.model["budget"]["max_calls"] == 40
    assert resumed.model["budget"]["attempts"] == 20
    assert service._artifact_text(resumed, "body") == before and len(service.provider.calls) == calls


def test_legacy_manual_event_prevents_default_migration(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    service.set_budget(state.run_id, 20, 2000000)
    state, store = service.repository.find(state.run_id)
    state.input["chapter_count"] = 12
    state.model["budget"].pop("source")
    store.save(state)
    preserved = service.refresh_automatic_budget(state.run_id)
    assert preserved.model["budget"]["source"] == "manual" and preserved.model["budget"]["max_calls"] == 20


def test_overlong_prior_body_does_not_reduce_last_chapter_target_to_100(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    state, store = service.repository.find(state.run_id)
    service._artifact_path(state, "body").write_text("1\n" + "我把钥匙交给她。" * 500 + "\n", encoding="utf-8")
    state.input["target_chars"] = 3000
    store.save(state)
    service.provider = SequenceProvider([reply("我关上了门。\n" + END_MARKER)])
    service.advance_stage(state.run_id)
    user = service.provider.calls[-1][-1]["content"]
    contract = json.loads(user.split("OUTPUT_CONTRACT:\n")[1])
    assert contract["chapter_target_chars"] >= 750


def test_long_partial_requests_a_close_with_adequate_output_room(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    service.provider = SequenceProvider([reply("我把钥匙交给她。" * 500, "length"),
        reply("我回到了自己的房间。\n" + END_MARKER)])
    service.advance_stage(state.run_id)
    closing_user = service.provider.calls[1][-1]["content"]
    contract = json.loads(closing_user.split("OUTPUT_CONTRACT:\n")[1])
    assert contract["close_chapter"] and "不再增加支线" in closing_user
    assert service.provider.parameters[1]["max_tokens"] == min(1536, service.settings.agent_max_tokens)


def test_retry_keeps_original_author_instruction_with_saved_partial(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    service.provider = SequenceProvider([reply("我接过钥匙，","length"), ProviderError("network")])
    with pytest.raises(AgentError):
        service.advance_stage(state.run_id, prompt="保持对话自然")
    service.provider = SequenceProvider([reply("走出了门。\n" + END_MARKER)])
    resumed = service.advance_stage(state.run_id, feedback="重试当前步骤")
    assert resumed.draft["next_section"] == 3
    assert "保持对话自然" in service.provider.calls[0][-1]["content"]
