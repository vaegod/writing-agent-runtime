import json
import threading

import pytest
from fastapi.testclient import TestClient

from agent_runtime.api import create_app
from agent_runtime.provider import ProviderResponse, ProviderError
from agent_runtime.service import AgentError
from agent_runtime.automatic_workflow import audit_findings
from agent_runtime.text_generation import END_MARKER
from test_simple_workflow import CoreProvider, service_for
from test_text_generation import reply


class AutomaticProvider(CoreProvider):
    def __init__(self):
        super().__init__()
        self.kinds = []
    def chat(self, messages, **kwargs):
        user = messages[-1]["content"]
        if "JSON_CONTRACT:" in user:
            contract = json.loads(user.split("JSON_CONTRACT:\n",1)[1])
            if "lead_options" in contract:
                self.calls.append(messages); self.kinds.append("package")
                payload={"title_options":[f"备选标题{i}" for i in range(10)],
                    "lead_options":["我把旧仓库的钥匙交给了同事，她答应晚些时候还给我。"*7 for _ in range(3)]}
                return ProviderResponse(json.dumps(payload,ensure_ascii=False),"fixture",1,{},"fixture","stop")
            if "issues" in contract:
                self.calls.append(messages)
                data=json.loads(user.split("DATA:\n",1)[1].split("\nJSON_CONTRACT:",1)[0])
                self.kinds.append(data["check_kind"])
                return ProviderResponse(json.dumps({"summary":"预置检查完成，仅用于验证流程。","issues":[]},ensure_ascii=False),"fixture",1,{},"fixture","stop")
        return super().chat(messages, **kwargs)


def make_auto(tmp_path):
    service=service_for(tmp_path)
    service.provider=AutomaticProvider()
    return service


def confirmed(service, count=3):
    state=service.create_run(premise="交接钥匙",chapter_count=count)
    state=service.advance_stage(state.run_id)
    return service.approve(state.run_id,checkpoint="outline",decision="approve")


def test_one_start_writes_all_chapters_reviews_and_waits_for_final_confirmation(tmp_path):
    service=make_auto(tmp_path)
    state=confirmed(service)
    prepared=service.prepare_automatic(state.run_id,state.revision)
    result=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert result.status=="waiting_approval" and result.phase=="submission"
    assert result.draft["next_section"]==4 and len(result.draft["chapters"])==3
    assert service.provider.kinds==["package","editorial","compliance"]
    assert not result.input["automatic"]["active"]
    editor_prompt=next(call[0]["content"] for call in service.provider.calls
        if '"check_kind": "editorial"' in call[-1]["content"])
    assert 'editorial-and-deai.md source_hash=' in editor_prompt
    calls=len(service.provider.calls)
    client=TestClient(create_app(service))
    response=client.post(f"/api/runs/{state.run_id}/approval",json={"checkpoint":"final_submission","decision":"approve"})
    assert response.status_code==200 and response.json()["status"]=="completed"
    assert len(service.provider.calls)==calls
    exported=service._artifact_text(service.repository.find(state.run_id)[0],"simple_text")
    assert "主导语" not in exported and "\n1\n" in exported and "<<<" not in exported


def test_auto_from_new_task_stops_at_outline_instead_of_writing_without_approval(tmp_path):
    service=make_auto(tmp_path)
    state=service.create_run(premise="交接钥匙")
    prepared=service.prepare_automatic(state.run_id,state.revision)
    result=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert result.status=="waiting_approval" and result.phase=="outline"
    assert not result.input["automatic"]["active"] and "body" not in result.artifacts
    client=TestClient(create_app(service))
    response=client.post(f"/api/runs/{state.run_id}/approval",json={"checkpoint":"outline","decision":"approve","auto_continue":True})
    assert response.status_code==200
    final=service.get_state(state.run_id)
    assert final.status=="waiting_approval" and final.phase=="submission"


def test_pause_saves_completed_model_response_and_resume_does_not_regenerate_it(tmp_path):
    service=make_auto(tmp_path)
    state=confirmed(service)
    original=service.provider.chat
    once=[False]
    def pause_on_first_prose(messages, **kwargs):
        result=original(messages,**kwargs)
        if not kwargs.get("json_mode") and not once[0]:
            once[0]=True; service.request_automatic_pause(state.run_id)
        return result
    service.provider.chat=pause_on_first_prose
    prepared=service.prepare_automatic(state.run_id,state.revision)
    paused=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert paused.status=="created" and not paused.input["automatic"]["active"]
    assert paused.input["simple_text_pending"]["complete"]
    prose_calls=lambda:sum("OUTPUT_CONTRACT:" in c[-1]["content"] for c in service.provider.calls)
    assert prose_calls()==1
    prepared=service.prepare_automatic(state.run_id,paused.revision)
    done=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert done.status=="waiting_approval" and prose_calls()==3


def test_duplicate_start_is_rejected_and_stale_worker_cannot_use_new_token(tmp_path):
    service=make_auto(tmp_path)
    state=confirmed(service)
    first=service.prepare_automatic(state.run_id,state.revision)
    with pytest.raises(AgentError):
        service.prepare_automatic(state.run_id,first.revision)
    service.request_automatic_pause(state.run_id)
    paused=service.run_automatic(state.run_id,first.input["automatic"]["token"])
    second=service.prepare_automatic(state.run_id,paused.revision)
    calls=len(service.provider.calls)
    service.run_automatic(state.run_id,first.input["automatic"]["token"])
    assert len(service.provider.calls)==calls and service.get_state(state.run_id).input["automatic"]["active"]
    final=service.run_automatic(state.run_id,second.input["automatic"]["token"])
    assert final.status=="waiting_approval"


def test_auto_pauses_on_manual_budget_instead_of_raising_it(tmp_path):
    service=make_auto(tmp_path)
    state=confirmed(service)
    state=service.set_budget(state.run_id,2,2000000)
    prepared=service.prepare_automatic(state.run_id,state.revision)
    blocked=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert blocked.status=="blocked" and not blocked.input["automatic"]["active"]
    assert blocked.model["budget"]["max_calls"]==2
    assert blocked.draft["next_section"]==1


def test_auto_continues_more_than_one_segment_group_without_per_chapter_click(tmp_path):
    service=make_auto(tmp_path)
    state=confirmed(service,count=1)
    original=service.provider.chat
    parts=iter([reply("我把钥匙拿出来，","length"),reply("走到了门边。","length"),
        reply("她站在灯下。","length"),reply("我们完成了交接。\n"+END_MARKER)])
    def segmented(messages,**kwargs):
        if not kwargs.get("json_mode"):
            service.provider.calls.append(messages)
            return next(parts)
        return original(messages,**kwargs)
    service.provider.chat=segmented
    prepared=service.prepare_automatic(state.run_id,state.revision,review=False,compliance=False)
    final=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert final.status=="waiting_approval"
    assert "我把钥匙拿出来，走到了门边。" in service._artifact_text(final,"body")


def test_quotes_are_checked_and_reports_never_replace_prose(tmp_path):
    body={1:"我把唯一的钥匙交给她。"}
    valid={"chapter_number":1,"quote":body[1],"severity":"FIX","reason":"需补衔接","suggestion":"说明交接时间"}
    invalid={**valid,"quote":"不存在的正文"}
    report=audit_findings({"summary":"检查","issues":[valid,invalid]},body,lead="",setting="")
    assert report["issues"]==[valid] and report["unverified_issues"]==[invalid]
    service=make_auto(tmp_path)
    state=confirmed(service,count=1)
    service.advance_stage(state.run_id)
    state=service.get_state(state.run_id)
    before=service._artifact_text(state,"body")
    prepared=service.prepare_automatic(state.run_id,state.revision)
    final=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert service._artifact_text(final,"body")==before
    service._artifact_path(final,"body").write_text(before+"作者新补的内容。",encoding="utf-8")
    with pytest.raises(ValueError,match="已变化"):
        service.approve(state.run_id,checkpoint="final_submission",decision="approve")


def test_active_worker_cannot_be_recovered_or_edited_while_inflight(tmp_path):
    service=make_auto(tmp_path)
    state=confirmed(service,count=1)
    prepared=service.prepare_automatic(state.run_id,state.revision)
    from agent_runtime.locking import file_lock
    _,store=service.repository.find(state.run_id)
    held,release=threading.Event(),threading.Event()
    def lease():
        with file_lock(store.agent_dir/"automatic.lock"):
            held.set(); release.wait(5)
    thread=threading.Thread(target=lease);thread.start();assert held.wait(2)
    try:
        with pytest.raises(AgentError,match="仍在运行"):
            service.recover_interrupted_run(state.run_id)
    finally:
        release.set();thread.join(5)
    recovered=service.recover_interrupted_run(state.run_id)
    assert recovered.status=="created" and not recovered.input["automatic"]["active"]


def test_network_failure_pauses_and_keeps_already_written_chapter(tmp_path):
    service=make_auto(tmp_path)
    state=confirmed(service)
    original=service.provider.chat
    seen=[0]
    def fail_second(messages, **kwargs):
        if not kwargs.get("json_mode"):
            seen[0]+=1
            if seen[0]==2:
                raise ProviderError("transient network failure")
        return original(messages, **kwargs)
    service.provider.chat=fail_second
    prepared=service.prepare_automatic(state.run_id,state.revision)
    blocked=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert blocked.status=="blocked" and blocked.draft["next_section"]==2
    before=service._artifact_text(blocked,"body")
    prepared=service.prepare_automatic(state.run_id,blocked.revision)
    done=service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    assert done.status=="waiting_approval" and service._artifact_text(done,"body").startswith(before)
    assert seen[0]==4  # Chapter one is not generated twice.


def test_cancel_discards_late_response_and_stops_automatic_worker(tmp_path):
    service=make_auto(tmp_path)
    state=confirmed(service)
    original=service.provider.chat
    def cancel_before_return(messages, **kwargs):
        result=original(messages, **kwargs)
        if not kwargs.get("json_mode"):
            service.cancel(state.run_id)
        return result
    service.provider.chat=cancel_before_return
    prepared=service.prepare_automatic(state.run_id,state.revision)
    with pytest.raises(AgentError):
        service.run_automatic(state.run_id,prepared.input["automatic"]["token"])
    cancelled=service.get_state(state.run_id)
    assert cancelled.status=="cancelled" and not cancelled.input["automatic"]["active"]
    assert "body" not in cancelled.artifacts
