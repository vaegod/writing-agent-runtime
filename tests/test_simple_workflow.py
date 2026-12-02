import copy
import json
import threading
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from agent_runtime.api import create_app
from agent_runtime.provider import ProviderResponse
from agent_runtime.service import AgentError
from agent_runtime.simple_workflow import numbered_blocks, is_simple
from agent_runtime.story_state import body_sections
from test_agent_reliability import make_service


class CoreProvider:
    is_offline_stub = True
    def __init__(self):
        self.calls = []
        self.bad_number = False
    def chat(self, messages, **kwargs):
        self.calls.append(messages)
        user = messages[-1]["content"]
        delimiter = "OUTPUT_CONTRACT:" if "OUTPUT_CONTRACT:" in user else "JSON_CONTRACT:"
        data = json.loads(user.split("DATA:\n",1)[1].split("\n"+delimiter,1)[0])
        contract = json.loads(user.split(delimiter+"\n",1)[1])
        if "sections" in contract:
            n = data["chapter_count"]
            payload = {"title": "旧钥匙的去向", "setting_markdown": "我与同事核对仓库货单，使用第一人称。", "character_names": [],
                "sections": [{"number": i, "title": f"场景{i}", "goal": f"推进第{i}个新行动"} for i in range(data.get("first_unwritten",1),n+1)]}
        else:
            n = contract["chapter_number"]
            rewriting = "instruction" in data
            content = f"我核对了第{n}张货单，找到等待的人。"+("这次我把交接时间写在了表上。" if rewriting else "")
            if self.bad_number:
                content = "第99章\n" + content
            return ProviderResponse(content + "\n<<<CHAPTER_END>>>", "core", 1,
                {"prompt_tokens":30,"completion_tokens":20,"total_tokens":50}, "fake", "stop")
        return ProviderResponse(json.dumps(payload, ensure_ascii=False), "core", 1,
                                {"prompt_tokens": 30,"completion_tokens":20,"total_tokens":50}, "fake")


def service_for(tmp_path):
    return make_service(tmp_path, CoreProvider())


def test_writing_loads_source_skill_and_rules_by_task(tmp_path):
    service = service_for(tmp_path)
    state = service.create_run(premise="旧钥匙与货单", genre_hint="悬疑推理", chapter_count=1)
    state = service.advance_stage(state.run_id)
    names = {row["name"] for row in state.selected_skills}
    assert names == {"fanqie-hit-short-story"}
    assert "TRUSTED SKILLS:" in service.provider.calls[-1][0]["content"]
    assert "methodology.md" in service.provider.calls[-1][0]["content"]
    assert "本机规则.md" in service.provider.calls[-1][0]["content"]
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    state = service.advance_stage(state.run_id)
    assert {row["name"] for row in state.selected_skills} == {"fanqie-hit-short-story"}
    service.propose_chapter_rewrite(state.run_id, chapter_number=1, instruction="明确交接时间", expected_revision=state.revision)
    assert "fanqie-short-story" in service.provider.calls[-1][0]["content"]
    assert {row["name"] for row in service.repository.find(state.run_id)[0].selected_skills} == {"fanqie-short-story"}


def test_missing_main_skill_blocks_generation_without_model_call(tmp_path):
    service = service_for(tmp_path)
    service.registry._skills.pop("fanqie-hit-short-story")
    state = service.create_run(premise="旧钥匙与货单")
    with pytest.raises(AgentError, match="Required writing skill"):
        service.advance_stage(state.run_id)
    state, _ = service.repository.find(state.run_id)
    assert state.status == "blocked"
    assert "Required writing skill" in state.errors[-1]["message"]
    assert service.provider.calls == []


def written(service, count=3):
    state = service.create_run(premise="旧钥匙与货单", chapter_count=count)
    state = service.advance_stage(state.run_id)
    assert state.status == "waiting_approval"
    service.approve(state.run_id, checkpoint="outline", decision="approve")
    for _ in range(count):
        state = service.advance_stage(state.run_id)
    return state


def test_default_mode_is_small_and_old_tasks_keep_advanced(tmp_path, monkeypatch):
    service = service_for(tmp_path)
    def forbidden(*args, **kwargs):
        raise AssertionError("Core mode must not use advanced memory/event/review paths")
    for name in ("ensure_memory_index_background", "_retrieve_memory", "_refresh_story_state", "_json_stage", "_run_review"):
        monkeypatch.setattr(service, name, forbidden)
    state = written(service)
    assert is_simple(state) and state.phase == "submission" and len(service.provider.calls) == 4
    assert state.story_state == {} and state.tool_results == []
    assert len(service.chapter_versions(state.run_id)["versions"]) == 3
    state, store = service.repository.find(state.run_id)
    state.input.pop("workflow_mode")
    store.save(state)
    assert not is_simple(service.repository.find(state.run_id)[0])


def test_candidate_does_not_write_until_adopt_and_other_bytes_are_preserved(tmp_path):
    service = service_for(tmp_path)
    state = written(service)
    path = service._artifact_path(state, "body")
    before = path.read_text(encoding="utf-8").replace("\n2\n","  \n\n2\n",1)
    path.write_text(before,encoding="utf-8")
    response = service.propose_chapter_rewrite(state.run_id, 2, "写清交接时间", state.revision)
    assert path.read_text(encoding="utf-8") == before
    candidate = response["candidate"]
    assert candidate["diff"]
    after = service.adopt_chapter_candidate(state.run_id, candidate["id"], response["run"]["revision"])
    actual = path.read_text(encoding="utf-8")
    assert numbered_blocks(actual)[1] == numbered_blocks(before)[1]
    assert numbered_blocks(actual)[3] == numbered_blocks(before)[3]
    assert "交接时间" in body_sections(actual)[2]
    versions = service.chapter_versions(state.run_id)["versions"]
    assert len(versions) == 4
    assert service.adopt_chapter_candidate(state.run_id, candidate["id"], 0)["already_applied"]
    assert len(service.chapter_versions(state.run_id)["versions"]) == 4


def test_stale_candidate_is_rejected_after_context_edit(tmp_path):
    service = service_for(tmp_path)
    state = written(service)
    response = service.propose_chapter_rewrite(state.run_id,2,"改写",state.revision)
    service._artifact_path(state,"setting").write_text("设定已被外部修改。",encoding="utf-8")
    with pytest.raises(ValueError,match="stale"):
        service.adopt_chapter_candidate(state.run_id,response["candidate"]["id"],response["run"]["revision"])


def test_restore_is_a_new_version_and_export_has_no_extra_model_call(tmp_path):
    service = service_for(tmp_path)
    state = written(service)
    original = service._artifact_text(state,"body")
    version = next(v for v in service.chapter_versions(state.run_id)["versions"] if v["chapter_number"]==2)
    response = service.propose_chapter_rewrite(state.run_id,2,"改写",state.revision)
    state = service.adopt_chapter_candidate(state.run_id,response["candidate"]["id"],response["run"]["revision"])["run"]
    restored = service.restore_chapter_version(state["run_id"],version["id"],state["revision"])
    assert service._artifact_text(restored,"body") == original
    assert len(service.chapter_versions(restored.run_id)["versions"]) == 5
    count = len(service.provider.calls)
    exported = service.export_simple_story(restored.run_id)
    assert exported.status=="completed" and len(service.provider.calls)==count
    assert service._artifact_text(exported,"simple_markdown").startswith("# 旧钥匙")
    assert "第3章" in service._artifact_text(exported,"simple_text")
    # Finished manuscripts remain editable, with exported snapshots preserved.
    response = service.propose_chapter_rewrite(exported.run_id,2,"再改",exported.revision)
    assert response["run"]["status"]=="completed"


def test_interrupted_commit_is_replayed_without_second_generation(tmp_path,monkeypatch):
    service = service_for(tmp_path)
    state = service.create_run(premise="恢复测试")
    service.advance_stage(state.run_id)
    service.approve(state.run_id,checkpoint="outline",decision="approve")
    original = service._simple_commit
    def crash(*args, **kwargs):
        raise OSError("commit interrupted")
    monkeypatch.setattr(service,"_simple_commit",crash)
    with pytest.raises(Exception,match="interrupted"):
        service.advance_stage(state.run_id)
    assert len(service.provider.calls)==2
    monkeypatch.setattr(service,"_simple_commit",original)
    state = service.advance_stage(state.run_id,feedback="retry")
    assert len(service.provider.calls)==2 and state.draft["next_section"]==2
    assert len(service.chapter_versions(state.run_id)["versions"])==1


def test_pending_commit_refuses_external_body_and_wrong_chapter_output(tmp_path,monkeypatch):
    service = service_for(tmp_path)
    state = written(service)
    service.provider.bad_number = True
    before=service._artifact_text(state,"body")
    with pytest.raises(Exception,match="chapter markers"):
        service.propose_chapter_rewrite(state.run_id,2,"改写",state.revision)
    assert service._artifact_text(service.get_state(state.run_id),"body")==before
    with pytest.raises(ValueError,match="version"):
        service.restore_chapter_version(state.run_id,"unknown",0)


def test_core_api_requires_revision_and_honors_imported_outline(tmp_path):
    service = service_for(tmp_path)
    client = TestClient(create_app(service))
    result=client.post("/api/runs",json={"premise":"输入","initial_plan":{"setting_markdown":"第一人称。","outline_markdown":"1行动。2结果。","section_count":2}})
    assert result.status_code==201 and result.json()["input"]["workflow_mode"]=="simple"
    assert result.json()["status"]=="waiting_approval" and len(service.provider.calls)==0
    runid=result.json()["run_id"]
    assert client.post(f"/api/runs/{runid}/chapters/1/rewrite",json={"instruction":"改写"}).status_code==422
    assert client.post(f"/api/runs/{runid}/export").status_code==409


def test_late_rewrite_is_discarded_after_cancel_and_concurrent_edit_rejected(tmp_path):
    service = service_for(tmp_path)
    competing_service = service_for(tmp_path)
    state = written(service)
    before = service._artifact_text(state, "body")
    ready, release = threading.Event(), threading.Event()
    original_chat = service.provider.chat
    def delayed(*args, **kwargs):
        ready.set()
        assert release.wait(5)
        return original_chat(*args, **kwargs)
    service.provider.chat = delayed
    errors = []
    def rewrite():
        try:
            service.propose_chapter_rewrite(state.run_id, 2, "改写", state.revision)
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=rewrite)
    thread.start()
    try:
        assert ready.wait(2)
        with pytest.raises(Exception, match="another worker"):
            competing_service.restore_chapter_version(state.run_id, "unknown", state.revision)
        service.cancel(state.run_id)
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive() and errors
    saved = service.get_state(state.run_id)
    assert saved.status == "cancelled"
    assert not saved.input["simple_candidates"]
    assert service._artifact_text(saved, "body") == before


def test_replay_refuses_body_changed_after_durable_commit_intent(tmp_path, monkeypatch):
    service = service_for(tmp_path)
    state = written(service, count=2)
    candidate = service.propose_chapter_rewrite(state.run_id, 2, "改写", state.revision)
    original_commit = service._simple_commit
    def interrupted(*args):
        raise OSError("commit interrupted")
    monkeypatch.setattr(service, "_simple_commit", interrupted)
    with pytest.raises(Exception, match="interrupted"):
        service.adopt_chapter_candidate(state.run_id, candidate["candidate"]["id"], candidate["run"]["revision"])
    state, store = service.repository.find(state.run_id)
    path = service._artifact_path(state, "body")
    external = path.read_text(encoding="utf-8") + "作者的新文字。"
    path.write_text(external, encoding="utf-8")
    calls = len(service.provider.calls)
    monkeypatch.setattr(service, "_simple_commit", original_commit)
    with pytest.raises(ValueError, match="refusing overwrite"):
        service._simple_commit(state, store)
    assert path.read_text(encoding="utf-8") == external
    assert len(service.provider.calls) == calls


def test_api_candidate_adoption_version_preview_restore_and_export(tmp_path):
    service = service_for(tmp_path)
    state = written(service, count=2)
    client = TestClient(create_app(service))
    prefix = f"/api/runs/{state.run_id}"
    original = service._artifact_text(state, "body")
    old_version = next(v for v in client.get(prefix + "/versions").json()["versions"] if v["chapter_number"] == 2)
    candidate = client.post(prefix + "/chapters/2/rewrite", json={"instruction":"交接时间", "expected_revision":state.revision})
    assert candidate.status_code == 200
    data = candidate.json()
    adopted = client.post(prefix + f"/candidates/{data['candidate']['id']}/adopt", json={"expected_revision": data["run"]["revision"]})
    assert adopted.status_code == 200
    preview = client.get(prefix + f"/versions/{old_version['id']}")
    assert preview.status_code == 200 and "content" in preview.json()
    assert service._artifact_text(service.get_state(state.run_id), "body") != original
    restored = client.post(prefix + f"/versions/{old_version['id']}/restore", json={"expected_revision":adopted.json()["run"]["revision"]})
    assert restored.status_code == 200
    assert service._artifact_text(service.get_state(state.run_id), "body") == original
    calls = len(service.provider.calls)
    assert client.post(prefix + "/export").status_code == 200
    assert len(service.provider.calls) == calls
