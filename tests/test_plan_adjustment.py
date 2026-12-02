import json
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from agent_runtime.api import create_app
from agent_runtime.provider import ProviderError, ProviderResponse
from agent_runtime.service import AgentError
from agent_runtime.simple_workflow import numbered_blocks
from test_simple_workflow import service_for, written, CoreProvider
from test_text_generation import ready, SequenceProvider, reply


def resize(service, state, count, target=None, instruction=""):
    return service.resize_chapter_plan(state.run_id, count, target, instruction, state.revision)


def test_growing_plan_preserves_written_body_setting_and_title(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    body = service._artifact_text(state, "body")
    setting = service._artifact_text(state, "setting")
    plan = deepcopy(state.input["simple_plan"])
    calls = len(service.provider.calls)
    adjusted = resize(service, state, 6, 6000, "把反击分两步展开")
    assert len(service.provider.calls) == calls  # Saving settings costs no model request.
    assert adjusted.phase == "outline" and adjusted.draft["next_section"] == 2
    assert adjusted.input["chapter_count"] == 6 and adjusted.input["target_chars"] == 6000
    assert service._artifact_text(adjusted, "body") == body
    planned = service.advance_stage(state.run_id)
    assert planned.status == "waiting_approval"
    assert planned.input["simple_plan"]["sections"][0] == plan["sections"][0]
    assert planned.input["simple_plan"]["title"] == plan["title"]
    assert service._artifact_text(planned, "setting") == setting
    assert service._artifact_text(planned, "body") == body
    assert {row["name"] for row in planned.selected_skills} == {"fanqie-short-story"}
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    done = service.advance_stage(state.run_id)
    assert done.draft["next_section"] == 3
    assert numbered_blocks(service._artifact_text(done, "body"))[1] == numbered_blocks(body)[1]
    assert "chapter_target_chars" in service.provider.calls[-1][-1]["content"]


def test_shrinking_unwritten_chapters_requires_new_outline_confirmation(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = service._artifact_text(state, "body")
    resize(service, state, 2, 2500)
    plan = service.advance_stage(state.run_id)
    assert plan.status == "waiting_approval" and len(plan.input["simple_plan"]["sections"]) == 2
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    done = service.advance_stage(state.run_id)
    assert done.phase == "submission" and done.input["chapter_count"] == 2
    assert numbered_blocks(service._artifact_text(done, "body"))[1] == numbered_blocks(before)[1]


def test_remove_all_unwritten_chapters_is_local_and_never_deletes_body(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = service._artifact_text(state, "body")
    calls = len(service.provider.calls)
    done = resize(service, state, 1)
    assert done.phase == "submission" and done.status == "created"
    assert len(done.input["simple_plan"]["sections"]) == 1
    assert service._artifact_text(done, "body") == before
    assert len(service.provider.calls) == calls
    service.export_simple_story(state.run_id)
    assert len(service.provider.calls) == calls


def test_cannot_reduce_below_written_count_or_use_stale_revision(tmp_path):
    service = service_for(tmp_path)
    state = written(service)
    before = service._artifact_text(state, "body")
    client = TestClient(create_app(service))
    url = f"/api/runs/{state.run_id}/chapter-plan"
    assert client.put(url, json={"chapter_count":2,"expected_revision":state.revision}).status_code == 409
    assert client.put(url, json={"chapter_count":4,"expected_revision":0}).status_code == 409
    assert client.put(url, json={"chapter_count":13,"expected_revision":state.revision}).status_code == 422
    assert service._artifact_text(service.repository.find(state.run_id)[0], "body") == before


def test_completed_story_can_be_extended_and_old_export_is_marked_stale(tmp_path):
    service = service_for(tmp_path)
    state = written(service)
    exported = service.export_simple_story(state.run_id)
    old_text = service._artifact_text(exported, "simple_text")
    body = service._artifact_text(exported, "body")
    resized = resize(service, exported, 5, 6000)
    assert resized.phase == "outline" and resized.input["simple_export_stale"]
    assert service._artifact_text(resized, "simple_text") == old_text
    service.advance_stage(state.run_id)
    approved = service.approve(state.run_id, checkpoint="outline", decision="approve")
    assert approved.draft["next_section"] == 4
    done = service.advance_stage(state.run_id)
    for n in (1,2,3):
        assert numbered_blocks(service._artifact_text(done,"body"))[n] == numbered_blocks(body)[n]


def test_revising_adjusted_outline_still_protects_written_prefix(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    prefix = deepcopy(state.input["simple_plan"]["sections"][0])
    resize(service, state, 4)
    service.advance_stage(state.run_id)
    service.approve(state.run_id, checkpoint="outline", decision="revise", feedback="把收尾写得更自然")
    revised = service.advance_stage(state.run_id)
    assert revised.status == "waiting_approval" and revised.input["simple_plan"]["sections"][0] == prefix
    assert revised.input["plan_adjustment"]["written_count"] == 1
    assert len(revised.input["simple_plan"]["sections"]) == 4


def test_inflight_partial_must_be_resolved_before_plan_changes(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    service.provider = SequenceProvider([reply("我接过钥匙，","length"), ProviderError("network")])
    with pytest.raises(AgentError):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    with pytest.raises(AgentError, match="未完成片段"):
        resize(service, blocked, 6, 6000)
    latest, _ = service.repository.find(state.run_id)
    assert latest.input["chapter_count"] == 3 and latest.input["simple_text_pending"]["text"] == "我接过钥匙，"


def test_model_cannot_replace_written_chapters_in_new_outline(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    before = service._artifact_text(state, "body")
    old_outline = service._artifact_text(state, "outline")
    resize(service, state, 4)
    service.provider.chat = lambda *args, **kwargs: ProviderResponse(json.dumps({"sections":[
        {"number":1,"title":"重写第一章","goal":"换掉已写故事"},
        {"number":2,"title":"另一章","goal":"别的目标"},
        {"number":3,"title":"另一章","goal":"别的目标"}]}), "fixture", 1, {}, "fixture")
    with pytest.raises(AgentError, match="未写章节"):
        service.advance_stage(state.run_id)
    blocked, _ = service.repository.find(state.run_id)
    assert service._artifact_text(blocked,"body") == before
    assert service._artifact_text(blocked,"outline") == old_outline


def test_external_body_change_during_replanning_is_not_overwritten(tmp_path):
    service = service_for(tmp_path)
    state = ready(service)
    resize(service, state, 4)
    original_chat = service.provider.chat
    path = service._artifact_path(state, "body")
    def changed(*args, **kwargs):
        path.write_text("1\n作者新写的正文。\n",encoding="utf-8")
        return original_chat(*args, **kwargs)
    service.provider.chat = changed
    with pytest.raises(AgentError, match="发生变化"):
        service.advance_stage(state.run_id)
    assert path.read_text(encoding="utf-8") == "1\n作者新写的正文。\n"


def test_plan_can_change_before_initial_outline_and_reserves_room_for_future(tmp_path):
    service = service_for(tmp_path)
    state = service.create_run(premise="钥匙")
    resized = resize(service,state,4,5000)
    assert not service.provider.calls and resized.input["chapter_count"] == 4
    planned = service.advance_stage(state.run_id)
    assert len(planned.input["simple_plan"]["sections"]) == 4
    service.approve(state.run_id,checkpoint="outline",decision="approve")
    first = service.advance_stage(state.run_id)
    service._artifact_path(first, "body").write_text("1\n" + "我把钥匙交还给她。" * 20 + "\n", encoding="utf-8")
    with pytest.raises(AgentError, match="提高总目标"):
        resize(service,first,5,100)
