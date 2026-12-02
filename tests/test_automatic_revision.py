from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import json

import pytest
from fastapi.testclient import TestClient

from agent_runtime.api import create_app
from agent_runtime.provider import ProviderError
from agent_runtime.service import AgentError
from agent_runtime.simple_workflow import numbered_blocks
from agent_runtime.story_state import body_sections
from agent_runtime.revision_workflow import revision_reference
from test_text_generation import reply
from test_writing_quality import GOOD, LOOP, prepared


GOOD2 = (
    "我把更改地址的单据压在台灯底下，请周师傅从头说一遍。原来收货人上午来过，"
    "临走前留下新的联系电话，却没有通知办公室。负责人脸色沉了下来，问他为什么擅自放行。"
    "周师傅从衣袋里取出收据，解释车子还在门外，木箱根本没有装上去。"
    "我到门外看了车厢，里面只有两卷防雨布。司机把行车记录递给我，最后一条仍是原来的地址。"
    "我请办公室联系原收货人，说明暂缓发货的原因。对方核对订单后，表示从未提出更换地址，"
    "也不知道上午来的人是谁。我当着大家的面重新登记货物数量，让司机在旧订单旁签字。"
    "负责人收起那张新单据，决定下午直接与客户见面。周师傅低着头擦车座，我没有继续责备他，"
    "只是把登记本递过去，请他补上访客到达的时间。仓库门再次锁好时，雨已经停了，"
    "司机在门边等着新的发货通知。我拿着确认过的订单回到办公室，拨通客户留下的正式号码。"
)


class RepairProvider:
    is_offline_stub = True
    def __init__(self,drafts=None,editorial=None,decision="repair"):
        self.drafts=list(drafts or [GOOD2])
        self.editorial=list(editorial or [])
        self.decision=decision
        self.calls=[]
        self.prose_calls=self.judgment_calls=self.editorial_calls=0
        self.hook=None
        self.fail_judge=False

    def chat(self,messages,**kwargs):
        self.calls.append(messages)
        user=messages[-1]["content"]
        delimiter="OUTPUT_CONTRACT:" if "OUTPUT_CONTRACT:" in user else "JSON_CONTRACT:"
        data=json.loads(user.split("DATA:\n",1)[1].split("\n"+delimiter,1)[0])
        contract=json.loads(user.split(delimiter+"\n",1)[1])
        if delimiter=="OUTPUT_CONTRACT:":
            self.prose_calls+=1
            value=self.drafts.pop(0)
            if isinstance(value,Exception):raise value
            result=reply(value+"\n<<<CHAPTER_END>>>")
            if self.hook:self.hook()
            return result
        if "pov_detected" in contract:
            self.judgment_calls+=1
            if self.fail_judge:
                self.fail_judge=False
                raise ProviderError("judge connection failed")
            payload={"passed":True,"pov_detected":data["contract"]["pov"],"issues":[],"summary":"fixture"}
        elif "decisions" in contract:
            payload={"decisions":[{"issue_id":i["id"],"action":self.decision,
                "reason":"原文与已确认设定明确支持这项判断，已独立核对。",
                "evidence_quote":i["quote"],
                "instruction":"修正本章事实衔接，保持核心设定。"} for i in data["issues"]]}
        elif "lead_options" in contract:
            payload={"title_options":["货单归还的那天"],"lead_options":[
                "我把旧仓库的钥匙交给了同事，她答应晚些时候还给我。"*7]*3}
        else:
            if data["check_kind"]=="editorial":
                self.editorial_calls+=1
                payload=self.editorial.pop(0) if self.editorial else {"summary":"整稿fixture","issues":[]}
            else:
                payload={"summary":"合规fixture","issues":[]}
        return reply(json.dumps(payload,ensure_ascii=False))


def complete_bad(tmp_path):
    service,state=prepared(tmp_path,count=2)
    state=service.advance_stage(state.run_id)
    state,store=service.repository.find(state.run_id)
    original=service._artifact_text(state,"body")+"2\n"+"\n".join([LOOP]*9)+"\n"
    service._set_artifact(state,store,"body","正文.md",original)
    state.phase,state.status="submission","waiting_approval"
    state.draft["chapters"]["2"]={"title":"追查货单","summary":"旧版短章"}
    state.draft["next_section"]=3
    state.input["automatic"]={"active":False,"stage":"confirmation","reports":{}}
    state.checkpoints.append({"name":"final_submission","status":"pending"})
    store.save(state)
    service.provider=RepairProvider()
    return service,state,original


def run_repair(service,state,**kwargs):
    state=service.prepare_automatic(state.run_id,state.revision,**kwargs)
    return service.run_automatic(state.run_id,state.input["automatic"]["token"])


def test_one_start_repairs_existing_manuscript_then_waits_for_unified_adoption(tmp_path):
    service,state,original=complete_bad(tmp_path)
    done=run_repair(service,state)
    assert done.status=="waiting_approval" and done.input["automatic_revision"]["status"]=="ready"
    assert service._artifact_text(done,"body")==original
    preview=service.revision_preview(state.run_id)
    assert [c["number"] for c in preview["chapters"]]==[2]
    assert preview["quality"]["passed"] and preview["chapters"][0]["content"]==GOOD2
    assert service.provider.prose_calls==1 and service.provider.judgment_calls==1
    assert "TRUSTED SKILLS:" in service.provider.calls[0][0]["content"]
    assert "next_chapter_text" in service.provider.calls[0][-1]["content"]
    judgment=next(c[-1]["content"] for c in service.provider.calls if '"pov_detected"' in c[-1]["content"])
    assert "original_chapter" in judgment and LOOP in judgment
    calls=len(service.provider.calls)
    adopted=service.adopt_automatic_revision(done.run_id,preview["id"],done.revision)
    assert adopted.status=="completed" and len(service.provider.calls)==calls
    body=service._artifact_text(adopted,"body")
    assert numbered_blocks(body)[1]==numbered_blocks(original)[1]
    assert body_sections(body)[2]==GOOD2
    assert adopted.input["automatic_revision"]["status"]=="adopted"
    assert adopted.input["simple_versions"][-1]["operation"]=="automatic_revision"


def test_old_final_confirmation_cannot_export_a_pending_revision(tmp_path):
    service,state,original=complete_bad(tmp_path)
    done=run_repair(service,state)
    client=TestClient(create_app(service))
    result=client.post(f"/api/runs/{state.run_id}/approval",json={"checkpoint":"final_submission","decision":"approve"})
    assert result.status_code==409
    assert service._artifact_text(service.get_state(state.run_id),"body")==original


def test_pause_and_resume_saved_revision_draft_without_second_generation(tmp_path):
    service,state,original=complete_bad(tmp_path)
    service.provider.hook=lambda:service.request_automatic_pause(state.run_id)
    paused=run_repair(service,state)
    assert paused.status=="created" and not paused.input["automatic"]["active"]
    assert paused.input["simple_text_pending"]["syntax_complete"]
    service.provider.hook=None
    done=run_repair(service,paused)
    assert done.input["automatic_revision"]["status"]=="ready"
    assert service.provider.prose_calls==1 and service._artifact_text(done,"body")==original


def test_judge_network_failure_resumes_without_rewriting(tmp_path):
    service,state,original=complete_bad(tmp_path)
    service.provider.fail_judge=True
    blocked=run_repair(service,state)
    assert blocked.status=="blocked"
    done=run_repair(service,blocked)
    assert done.input["automatic_revision"]["status"]=="ready"
    assert service.provider.prose_calls==1 and service.provider.judgment_calls==2
    assert service._artifact_text(done,"body")==original


def test_failed_generated_revision_is_never_adoptable(tmp_path):
    service,state,original=complete_bad(tmp_path)
    service.provider=RepairProvider(["\n".join([LOOP]*9)]*3)
    blocked=run_repair(service,state)
    assert blocked.status=="blocked" and service.provider.prose_calls==3
    assert service._artifact_text(blocked,"body")==original
    r=blocked.input["automatic_revision"]
    with pytest.raises(ValueError):
        service.adopt_automatic_revision(state.run_id,r["id"],blocked.revision)


def editorial_problem():
    return {"summary":"仍有衔接问题","issues":[{"source":"body","chapter_number":2,
        "quote":"我没有继续责备他","severity":"FIX","category":"plot",
        "reason":"本章的行动仍未承接上一章事实","suggestion":"修正衔接"}]}


def test_whole_manuscript_repairs_are_bounded_to_two_rounds(tmp_path):
    service,state,original=complete_bad(tmp_path)
    service.provider=RepairProvider([GOOD2,GOOD2],[editorial_problem()]*3)
    blocked=run_repair(service,state)
    assert blocked.status=="blocked" and "两轮" in blocked.errors[-1]["message"]
    assert blocked.input["automatic_revision"]["round"]==2
    assert service.provider.prose_calls==2 and service._artifact_text(blocked,"body")==original


def test_editorial_false_positive_is_rechecked_without_rewriting_good_prose(tmp_path):
    service,state,original=complete_bad(tmp_path)
    service._artifact_path(state,"body").write_text("1\n"+GOOD+"\n2\n"+GOOD2+"\n",encoding="utf-8")
    state,store=service.repository.find(state.run_id)
    state.status="created"
    store.save(state)
    service.provider=RepairProvider(editorial=[editorial_problem()],decision="dismiss")
    done=run_repair(service,state)
    assert done.status=="waiting_approval" and done.input["automatic"]["stage"]=="confirmation"
    assert done.input["automatic_revision"]["status"]=="dismissed"
    assert service.provider.prose_calls==0 and done.input["automatic"]["review_decisions"]


def test_core_plot_change_asks_author_and_preserves_original(tmp_path):
    service,state,original=complete_bad(tmp_path)
    service.provider=RepairProvider(editorial=[editorial_problem()],decision="ask_author")
    blocked=run_repair(service,state)
    assert blocked.status=="blocked" and "作者判断" in blocked.errors[-1]["message"]
    assert service._artifact_text(blocked,"body")==original
    assert blocked.input["automatic_revision"]["author_question"]


def test_candidate_is_stale_after_external_edit_and_discard_keeps_author_edit(tmp_path):
    service,state,original=complete_bad(tmp_path)
    done=run_repair(service,state)
    altered=original+"作者追加的一句。"
    service._artifact_path(done,"body").write_text(altered,encoding="utf-8")
    with pytest.raises(ValueError,match="变化"):
        service.adopt_automatic_revision(done.run_id,done.input["automatic_revision"]["id"],done.revision)
    discarded=service.discard_automatic_revision(done.run_id,done.revision)
    assert discarded.input["automatic_revision"]["status"]=="discarded"
    assert service._artifact_text(discarded,"body")==altered


def test_candidate_tampering_is_rejected(tmp_path):
    service,state,original=complete_bad(tmp_path)
    done=run_repair(service,state)
    (service._artifact_path(done,"body").parent/done.input["automatic_revision"]["working_path"]).write_text(
        "1\n被改动的候选。",encoding="utf-8")
    with pytest.raises(ValueError,match="校验"):
        service.adopt_automatic_revision(done.run_id,done.input["automatic_revision"]["id"],done.revision)
    assert service._artifact_text(done,"body")==original


def test_api_repair_preview_and_unified_adoption(tmp_path):
    service,state,original=complete_bad(tmp_path)
    client=TestClient(create_app(service))
    result=client.post(f"/api/runs/{state.run_id}/automatic",json={"expected_revision":state.revision,"repair":True})
    assert result.status_code==202
    preview=client.get(f"/api/runs/{state.run_id}/revision").json()
    current=service.get_state(state.run_id)
    result=client.post(f"/api/runs/{state.run_id}/revision/adopt",json={
        "candidate_id":preview["id"],"expected_revision":current.revision})
    assert result.status_code==200 and result.json()["status"]=="completed"


def test_repair_budget_exhaustion_preserves_original_and_durable_progress(tmp_path):
    service,state,original=complete_bad(tmp_path)
    service.set_budget(state.run_id,state.model["budget"]["attempts"],2000000)
    state=service.get_state(state.run_id)
    blocked=run_repair(service,state)
    assert blocked.status=="blocked" and service._artifact_text(blocked,"body")==original
    assert service.provider.prose_calls==0
    service.set_budget(state.run_id,30,2000000)
    state=service.get_state(state.run_id)
    done=run_repair(service,state)
    assert done.input["automatic_revision"]["status"]=="ready"


def test_multiple_chapters_repair_in_order_using_updated_previous_chapter(tmp_path):
    service,state,original=complete_bad(tmp_path)
    original="1\n"+"\n".join([LOOP]*9)+"\n2\n我出了门。\n"
    service._artifact_path(state,"body").write_text(original,encoding="utf-8")
    service.provider=RepairProvider([GOOD,GOOD2])
    done=run_repair(service,state)
    assert done.input["automatic_revision"]["status"]=="ready"
    prose=[call for call in service.provider.calls if "OUTPUT_CONTRACT:" in call[-1]["content"]]
    assert len(prose)==2 and GOOD in prose[1][-1]["content"]
    assert [c["number"] for c in service.revision_preview(state.run_id)["chapters"]]==[1,2]
    assert service._artifact_text(done,"body")==original


def test_revision_generation_does_not_receive_damaged_next_chapter_prose(tmp_path):
    service,state,original=complete_bad(tmp_path)
    original="1\n"+"\n".join([LOOP]*9)+"\n2\n后章独有的损坏原文，不能被复制到第一章。\n"
    service._artifact_path(state,"body").write_text(original,encoding="utf-8")
    service.provider=RepairProvider([GOOD,GOOD2])
    done=run_repair(service,state)
    first=next(c[-1]["content"] for c in service.provider.calls if "OUTPUT_CONTRACT:" in c[-1]["content"])
    data=json.loads(first.split("DATA:\n",1)[1].split("\nOUTPUT_CONTRACT:",1)[0])
    assert data["next_chapter_text"]=="" and data["next_chapter_summary"]==""
    assert "后章独有的损坏原文" not in first
    assert data["current_chapter"].count(LOOP)==1
    assert data["writing_scope"]["chapter_number"]==1
    assert done.input["automatic_revision"]["status"]=="ready"


def test_reference_compaction_removes_only_long_matching_blocks_not_original_files():
    repeated="\n".join(f"这是前章已经完成的第{i}个具体动作，不应再把相同过程完整写入后章正文。" for i in range(6))
    original="本章新行动开始。\n"+repeated+"\n本章独有的新结果。"
    compact=revision_reference(original,{1:repeated})
    assert repeated not in compact and "本章新行动开始" in compact and "本章独有的新结果" in compact
    assert repeated in original


def test_automatic_revision_budget_estimate_stays_inside_configured_cap(tmp_path):
    service,state,original=complete_bad(tmp_path)
    state,store=service.repository.find(state.run_id)
    state.model["budget"].update(attempts=38,max_calls=40,source="automatic")
    store.save(state)
    done=run_repair(service,state)
    assert done.input["automatic_revision"]["status"]=="ready"
    assert done.model["budget"]["max_calls"]<=service.settings.run_max_calls
    assert done.model["budget"]["max_calls"]==49
    assert done.model["budget"]["attempts"]>=38


def test_working_copy_is_not_visible_as_original_to_other_requests(tmp_path):
    service,state,original=complete_bad(tmp_path)
    def read_elsewhere():
        with ThreadPoolExecutor(max_workers=1) as pool:
            visible=pool.submit(lambda:service._artifact_text(service.get_state(state.run_id),"body")).result()
        assert visible==original
    service.provider.hook=read_elsewhere
    done=run_repair(service,state)
    assert done.input["automatic_revision"]["status"]=="ready"


def test_interrupted_working_copy_write_recovers_without_regenerating(tmp_path,monkeypatch):
    service,state,original=complete_bad(tmp_path)
    atomic=service._atomic_text
    failed=[False]
    def crash(path,text):
        if str(path).endswith("working.md") and GOOD2 in text and not failed[0]:
            failed[0]=True
            raise OSError("working copy write interrupted")
        return atomic(path,text)
    monkeypatch.setattr(service,"_atomic_text",crash)
    blocked=run_repair(service,state)
    assert blocked.status=="blocked" and blocked.input["automatic_revision"]["working_transaction"]
    done=run_repair(service,blocked)
    assert done.input["automatic_revision"]["status"]=="ready"
    assert service.provider.prose_calls==1 and service._artifact_text(done,"body")==original


def test_interrupted_batch_adoption_recovers_without_duplicate_versions(tmp_path,monkeypatch):
    service,state,original=complete_bad(tmp_path)
    done=run_repair(service,state)
    identifier=done.input["automatic_revision"]["id"]
    body_path=service._artifact_path(done,"body")
    atomic=service._atomic_text
    failed=[False]
    def crash(path,text):
        result=atomic(path,text)
        if path==body_path and GOOD2 in text and not failed[0]:
            failed[0]=True
            raise OSError("batch commit interrupted after body replacement")
        return result
    monkeypatch.setattr(service,"_atomic_text",crash)
    with pytest.raises(OSError):
        service.adopt_automatic_revision(done.run_id,identifier,done.revision)
    staged=service.get_state(done.run_id)
    assert staged.input["simple_batch_transaction"]
    calls=len(service.provider.calls)
    adopted=service.adopt_automatic_revision(done.run_id,identifier,staged.revision)
    assert adopted.status=="completed" and len(service.provider.calls)==calls
    assert len([v for v in adopted.input["simple_versions"] if v["operation"]=="automatic_revision"])==1


def test_missing_plan_evidence_does_not_trigger_blind_revision(tmp_path):
    service,state,original=complete_bad(tmp_path)
    service.provider=RepairProvider(editorial=[editorial_problem()])
    original_chat=service.provider.chat
    def unsupported(messages,**kwargs):
        answer=original_chat(messages,**kwargs)
        if '"decisions"' in messages[-1]["content"]:
            payload=json.loads(answer.text)
            payload["decisions"][0]["evidence_quote"]="原文没有这句"
            return reply(json.dumps(payload,ensure_ascii=False))
        return answer
    service.provider.chat=unsupported
    blocked=run_repair(service,state)
    assert blocked.status=="blocked" and "计划格式" in blocked.errors[-1]["message"]
    assert service.provider.prose_calls==1 and service._artifact_text(blocked,"body")==original
