import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from agent_runtime.api import create_app
from agent_runtime.provider import ProviderError
from agent_runtime.service import AgentError
from agent_runtime.story_state import body_sections, text_hash
from agent_runtime.writing_quality import inspect_chapter, inspect_document, audit_semantic, quote_matches
from test_simple_workflow import CoreProvider, service_for
from test_text_generation import reply
from test_automatic_workflow import AutomaticProvider


GOOD = (
    "我在门口等到仓库负责人，把昨日的货单递到他面前。他没有接，只问钥匙去了哪里。"
    "我翻开签收本，指给他看末页的名字，随后把交接时间和当班人员写在纸上。"
    "窗外的雨越下越大，他走到柜子前取出另一本登记簿。两份记录相差一小时，"
    "那一小时里只有周师傅回来过。我拨通办公室的电话，请周师傅带着原始单据过来。"
    "他在电话里沉默片刻，答应十分钟后到。我没有先下结论，而是请负责人暂缓发送货物，"
    "让两名搬运工核对箱号。他们发现最下面的木箱贴着新标签，旧标签却还露出一角。"
    "我抄下两个号码，把封条上的裂口拍了下来。门口传来自行车的铃声，周师傅进来时"
    "一直盯着那个木箱。他从口袋里拿出一张手写单据，说这批货的收货地址昨天改过。"
)
LOOP = "“那……那怎么办？”他脸色惨白，双腿开始打颤。"
VOICE = {"pov":"first_person", "narrator_name":"林晚"}


class QualityProvider(CoreProvider):
    def __init__(self, drafts=None, judgments=None):
        super().__init__()
        self.drafts = list(drafts or [GOOD])
        self.judgments = list(judgments or [])
        self.prose_calls = self.review_calls = self.patch_calls = 0

    def chat(self, messages, **kwargs):
        user = messages[-1]["content"]
        if "OUTPUT_CONTRACT:" in user:
            self.calls.append(messages)
            self.prose_calls += 1
            return reply(self.drafts.pop(0) + "\n<<<CHAPTER_END>>>")
        contract = json.loads(user.split("JSON_CONTRACT:\n",1)[1])
        if "verdicts" in contract:
            self.calls.append(messages)
            data=json.loads(user.split("DATA:\n",1)[1].split("\nJSON_CONTRACT:",1)[0])
            return reply(json.dumps({"verdicts":[{"index":c["index"],"decision":"BLOCK","reason":"fixture",
                "context_quote":data["setting"][:30]} for c in data["claims"]]},ensure_ascii=False))
        if "edits" in contract:
            self.calls.append(messages);self.patch_calls+=1
            data=json.loads(user.split("DATA:\n",1)[1].split("\nJSON_CONTRACT:",1)[0])
            base=data["candidate"];target=self.drafts.pop(0)
            quote=data["verified_issues"][0]["quote"];index=base.index(quote)
            prefix,suffix=base[:index],base[index+len(quote):]
            replacement=target[len(prefix):len(target)-len(suffix)] if suffix else target[len(prefix):]
            return reply(json.dumps({"edits":[{"issue_indices":[0],"old":quote,"new":replacement}]},ensure_ascii=False))
        if "pov_detected" in contract:
            self.calls.append(messages)
            self.review_calls += 1
            value = self.judgments.pop(0) if self.judgments else {
                "passed":True,"pov_detected":"first_person","summary":"预置审查通过","issues":[]}
            if isinstance(value,Exception):
                raise value
            return reply(json.dumps(value,ensure_ascii=False))
        return super().chat(messages,**kwargs)


def prepared(tmp_path, drafts=None, judgments=None, count=1):
    service = service_for(tmp_path)
    service.settings = replace(service.settings,writing_quality_checks=True)
    service.provider = QualityProvider(drafts,judgments)
    state = service.create_run(premise="交接货物",chapter_count=count,target_chars=300*count,narrator_name="林晚")
    state = service.advance_stage(state.run_id)
    state = service.approve(state.run_id,checkpoint="outline",decision="approve")
    return service,state


def test_raw_repetition_is_rejected_before_commit_then_repaired(tmp_path):
    service,state = prepared(tmp_path,["\n".join([LOOP]*9),GOOD])
    done = service.advance_stage(state.run_id)
    assert body_sections(service._artifact_text(done,"body"))[1] == GOOD
    assert service.provider.prose_calls == 2 and service.provider.review_calls == 1
    assert done.input["chapter_quality"]["1"]["passed"]
    _,store = service.repository.find(state.run_id)
    rejected = list(store.reports_dir.glob("quality_rejected_*.json"))
    assert len(rejected)==1 and LOOP in rejected[0].read_text(encoding="utf-8")
    assert "quality_feedback" in service.provider.calls[-2][-1]["content"]


def test_bad_drafts_stop_after_two_repairs_without_committing(tmp_path):
    service,state = prepared(tmp_path,["\n".join([LOOP]*9)]*3)
    with pytest.raises(AgentError,match="质量检查"):
        service.advance_stage(state.run_id)
    blocked = service.get_state(state.run_id)
    assert blocked.status=="blocked" and "body" not in blocked.artifacts
    assert blocked.input["simple_text_pending"]["repair_attempts"]==3
    assert service.provider.prose_calls==3 and service.provider.review_calls==0
    with pytest.raises(AgentError):
        service.advance_stage(state.run_id)
    assert service.provider.prose_calls==3


def test_end_marker_does_not_accept_synopsis_as_chapter(tmp_path):
    service,state = prepared(tmp_path,["我走了出去。"]*3)
    with pytest.raises(AgentError):
        service.advance_stage(state.run_id)
    blocked = service.get_state(state.run_id)
    assert blocked.input["writing_quality_issue"]["issues"][0]["code"]=="chapter_too_short"
    assert blocked.draft["next_section"]==1 and "body" not in blocked.artifacts


def test_fixed_narrator_shift_is_blocked_but_other_characters_can_act():
    shifted = GOOD.replace("我","林晚")
    report = inspect_chapter(shifted,number=1,target=300,contract=VOICE)
    assert any(i["code"]=="narrator_switched" for i in report["issues"])
    assert inspect_chapter(GOOD,number=1,target=300,contract=VOICE)["passed"]
    dialogue = GOOD + '“我不知道。”他说。她走到窗口，把伞放下。'
    assert inspect_chapter(dialogue,number=1,target=300,contract=VOICE)["passed"]


def test_semantic_review_checks_literal_evidence_and_pov():
    good = {"passed":True,"pov_detected":"first_person","issues":[]}
    assert audit_semantic(good,GOOD,VOICE)["passed"]
    assert quote_matches("我在门口\n等到仓库负责人",GOOD)
    bad = {**good,"issues":[{"quote":"根本不存在的原句","reason":"问题","suggestion":"改写"}]}
    assert audit_semantic(bad,GOOD,VOICE)["manual_review_required"]
    assert not audit_semantic({**good,"pov_detected":"third_person"},GOOD,VOICE)["passed"]
    assert not quote_matches("我在门外等到仓库负责人",GOOD)


def test_supported_semantic_issue_repairs_unadopted_draft(tmp_path):
    issue={"passed":False,"pov_detected":"first_person","issues":[{
        "quote":"我抄下两个号码","reason":"这次应由负责人抄写，违背本章安排","suggestion":"改为负责人抄写"}]}
    fixed=GOOD.replace("我抄下两个号码","负责人抄下两个号码")
    service,state=prepared(tmp_path,[GOOD,fixed],[issue])
    done=service.advance_stage(state.run_id)
    assert body_sections(service._artifact_text(done,"body"))[1]==fixed
    assert service.provider.prose_calls==1 and service.provider.patch_calls==1 and service.provider.review_calls==2


def test_failed_rewrite_and_successful_candidate_both_preserve_adopted_body(tmp_path):
    service,state=prepared(tmp_path)
    state=service.advance_stage(state.run_id)
    before=service._artifact_text(state,"body")
    service.provider=QualityProvider(["\n".join([LOOP]*9)]*3)
    with pytest.raises(AgentError):
        service.propose_chapter_rewrite(state.run_id,1,"压缩重复",state.revision)
    state=service.get_state(state.run_id)
    assert service._artifact_text(state,"body")==before
    service.discard_chapter_partial(state.run_id,state.revision)
    state=service.get_state(state.run_id)
    service.provider=QualityProvider([GOOD+"我请他坐下，把单据摊开。"])
    candidate=service.propose_chapter_rewrite(state.run_id,1,"补充交接行动",state.revision)
    assert candidate["candidate"]["content"]!=GOOD
    assert service._artifact_text(service.get_state(state.run_id),"body")==before


def test_unsupported_semantic_judgment_stops_without_blind_rewrite(tmp_path):
    bad={"passed":False,"pov_detected":"first_person","issues":[{
        "quote":"原文没有这句话","reason":"误报","suggestion":"增加物件"}]}
    service,state=prepared(tmp_path,judgments=[bad,bad])
    with pytest.raises(AgentError):
        service.advance_stage(state.run_id)
    assert service.provider.prose_calls==1 and service.provider.review_calls==2
    saved=service.get_state(state.run_id)
    assert "body" not in saved.artifacts
    assert saved.input["simple_text_pending"]["text"]==GOOD
    assert saved.input["simple_text_pending"]["syntax_complete"]
    assert saved.input["simple_text_pending"].get("repair_attempts",0)==0


def test_review_network_failure_resumes_saved_draft_without_regeneration(tmp_path):
    service,state=prepared(tmp_path,judgments=[ProviderError("review disconnected")])
    with pytest.raises(AgentError,match="disconnected"):
        service.advance_stage(state.run_id)
    saved=service.get_state(state.run_id)
    assert saved.input["simple_text_pending"]["syntax_complete"]
    assert not saved.input["simple_text_pending"]["complete"]
    done=service.advance_stage(state.run_id,feedback="重试当前步骤")
    assert body_sections(service._artifact_text(done,"body"))[1]==GOOD
    assert service.provider.prose_calls==1 and service.provider.review_calls==2


def test_external_edit_during_judgment_never_commits_candidate(tmp_path):
    service,state=prepared(tmp_path)
    original=service.provider.chat
    def change_setting(messages,**kwargs):
        answer=original(messages,**kwargs)
        if '"pov_detected"' in messages[-1]["content"]:
            service._artifact_path(state,"setting").write_text("作者更新了设定。",encoding="utf-8")
        return answer
    service.provider.chat=change_setting
    with pytest.raises(AgentError,match="审查期间"):
        service.advance_stage(state.run_id)
    assert "body" not in service.get_state(state.run_id).artifacts


def test_complete_bad_document_cannot_export_or_spend_more_on_reviews(tmp_path):
    service,state=prepared(tmp_path)
    state=service.advance_stage(state.run_id)
    body=service._artifact_path(state,"body")
    bad="1\n"+"\n".join([LOOP]*12)
    body.write_text(bad,encoding="utf-8")
    calls=len(service.provider.calls)
    with pytest.raises(ValueError,match="质量检查"):
        service.export_simple_story(state.run_id)
    saved=service.get_state(state.run_id)
    with pytest.raises(AgentError,match="重复"):
        service.prepare_automatic(state.run_id,saved.revision,repair=False)
    assert len(service.provider.calls)==calls and body.read_text(encoding="utf-8")==bad
    assert "simple_text" not in saved.artifacts


def test_final_export_requires_current_semantic_review(tmp_path):
    service,state=prepared(tmp_path)
    state=service.advance_stage(state.run_id)
    service._artifact_path(state,"setting").write_text("设定被作者更新。",encoding="utf-8")
    with pytest.raises(ValueError,match="语义审查"):
        service.export_simple_story(state.run_id)


def test_semantic_false_positive_can_be_dismissed_with_reason_but_objective_check_cannot(tmp_path):
    service,state=prepared(tmp_path)
    state=service.advance_stage(state.run_id)
    state,store=service.repository.find(state.run_id)
    state.input["automatic"]={"package":{"lead":"导语"},"reports":{}}
    fingerprint=service._automatic_fingerprint(state)
    state.input["automatic"]["reports"]["editorial"]={"fingerprint":fingerprint,"issues":[{
        "severity":"BLOCK","quote":"他没有接","reason":"错误推断人物不能接货单","suggestion":"修改"}]}
    store.save(state)
    with pytest.raises(ValueError,match="严重问题"):
        service.export_simple_story(state.run_id)
    state=service.get_state(state.run_id)
    state=service.dismiss_review_issue(state.run_id,"editorial",0,"原文只是他此刻不接，并未设定他不能接。",state.revision)
    assert state.input["automatic"]["reports"]["editorial"]["issues"][0]["dismissal"]
    assert service.export_simple_story(state.run_id).status=="completed"


def test_api_exposes_pov_contract_and_local_check(tmp_path):
    service,state=prepared(tmp_path)
    client=TestClient(create_app(service))
    created=client.post("/api/runs",json={"premise":"交接","narrative_pov":"third_person","narrator_name":"王宁"})
    assert created.status_code==201
    assert created.json()["input"]["narrative_contract"]=={"pov":"third_person","narrator_name":"王宁"}
    calls=len(service.provider.calls)
    report=client.post(f"/api/runs/{state.run_id}/writing-quality")
    assert report.status_code==200 and report.json()["model_calls"]==0
    assert len(service.provider.calls)==calls


def test_quality_budget_includes_judgment_and_respects_cap_and_manual_limit(tmp_path):
    service,state=prepared(tmp_path)
    large=service.create_run(premise="年代故事",chapter_count=12,target_chars=12000)
    assert large.model["budget"]["max_calls"]==min(service.settings.run_max_calls,52)
    manual=service.set_budget(large.run_id,5,2000000)
    assert manual.model["budget"]["max_calls"]==5 and manual.model["budget"]["source"]=="manual"


def test_repetition_without_blank_paragraph_breaks_and_imbalanced_chapters():
    body="1\n"+GOOD+"\n2\n"+"\n".join([LOOP]*12)+"\n3\n我出了门。"
    report=inspect_document(body,chapter_count=3,target_chars=900,contract=VOICE)
    assert not report["passed"]
    assert any(i.get("count")==12 for i in report["issues"])
    assert any(i["code"]=="chapter_too_short" and i["chapter_number"]==3 for i in report["issues"])


class AutoQualityProvider(AutomaticProvider):
    def __init__(self,drafts):
        super().__init__()
        self.drafts=list(drafts)
        self.judgments=[]
        self.prose_calls=self.review_calls=0

    def chat(self,messages,**kwargs):
        user=messages[-1]["content"]
        if "OUTPUT_CONTRACT:" in user or '"pov_detected"' in user:
            return QualityProvider.chat(self,messages,**kwargs)
        return super().chat(messages,**kwargs)


def test_automatic_quality_failure_preserves_prior_chapter_and_stops(tmp_path):
    service,state=prepared(tmp_path,count=2)
    state=service.advance_stage(state.run_id)
    before=service._artifact_text(state,"body")
    service.provider=AutoQualityProvider(["\n".join([LOOP]*9)]*3)
    state=service.prepare_automatic(state.run_id,state.revision)
    done=service.run_automatic(state.run_id,state.input["automatic"]["token"])
    assert done.status=="blocked" and not done.input["automatic"]["active"]
    assert done.draft["next_section"]==2 and service._artifact_text(done,"body")==before
    assert service.provider.prose_calls==3 and service.provider.review_calls==0
    assert "simple_text" not in done.artifacts


def test_automatic_valid_story_checks_chapter_then_waits_for_confirmation(tmp_path):
    service,state=prepared(tmp_path)
    service.provider=AutoQualityProvider([GOOD])
    state=service.prepare_automatic(state.run_id,state.revision)
    done=service.run_automatic(state.run_id,state.input["automatic"]["token"])
    assert done.status=="waiting_approval" and done.input["automatic"]["stage"]=="confirmation"
    assert service.provider.prose_calls==1 and service.provider.review_calls==1
    calls=len(service.provider.calls)
    done=service.approve(state.run_id,checkpoint="final_submission",decision="approve")
    assert done.status=="completed" and len(service.provider.calls)==calls


def test_unverified_serious_editorial_issue_cannot_be_treated_as_passed(tmp_path):
    service,state=prepared(tmp_path)
    state=service.advance_stage(state.run_id)
    state,store=service.repository.find(state.run_id)
    state.input["automatic"]={"package":{"lead":"导语"},"reports":{}}
    state.input["automatic"]["reports"]["editorial"]={
        "fingerprint":service._automatic_fingerprint(state),"issues":[],
        "unverified_issues":[{"severity":"BLOCK","quote":"无法核对的原句"}]}
    store.save(state)
    with pytest.raises(ValueError,match="无法核对"):
        service.export_simple_story(state.run_id)


def test_tampered_candidate_cannot_bypass_quality_at_adoption(tmp_path):
    service,state=prepared(tmp_path)
    state=service.advance_stage(state.run_id)
    before=service._artifact_text(state,"body")
    service.provider=QualityProvider([GOOD+"我请他坐下，把单据摊开。"])
    result=service.propose_chapter_rewrite(state.run_id,1,"增加交接",state.revision)
    state,store=service.repository.find(state.run_id)
    identifier=result["candidate"]["id"]
    state.input["simple_candidates"][identifier]["content"]=GOOD+"我又凭空拿出了另一把钥匙。"
    store.save(state)
    with pytest.raises(ValueError,match="语义审查"):
        service.adopt_chapter_candidate(state.run_id,identifier,state.revision)
    assert service._artifact_text(service.get_state(state.run_id),"body")==before


def test_legacy_cached_bad_draft_is_blocked_and_can_be_discarded(tmp_path):
    service,state=prepared(tmp_path)
    state,store=service.repository.find(state.run_id)
    state.input["simple_pending"]={"kind":"draft","number":1,"content":"\n".join([LOOP]*9),
        "summary":"旧版草稿","fingerprint":service._simple_fingerprint(state)}
    store.save(state)
    calls=len(service.provider.calls)
    with pytest.raises(AgentError,match="程序检查"):
        service.advance_stage(state.run_id)
    state=service.get_state(state.run_id)
    assert "body" not in state.artifacts and len(service.provider.calls)==calls
    state=service.discard_chapter_partial(state.run_id,state.revision)
    assert "simple_pending" not in state.input
    state=service.advance_stage(state.run_id)
    assert body_sections(service._artifact_text(state,"body"))[1]==GOOD


def test_rewrite_adoption_and_restore_keep_matching_quality_verdicts(tmp_path):
    service,state=prepared(tmp_path)
    state=service.advance_stage(state.run_id)
    version=service.chapter_versions(state.run_id)["versions"][0]
    service.provider=QualityProvider([GOOD+"我请他坐下，把单据摊开。"])
    proposed=service.propose_chapter_rewrite(state.run_id,1,"增加交接",state.revision)
    state=service.adopt_chapter_candidate(state.run_id,proposed["candidate"]["id"],proposed["run"]["revision"])["run"]
    adopted=service.get_state(state["run_id"])
    assert service.export_simple_story(adopted.run_id).status=="completed"
    adopted=service.get_state(adopted.run_id)
    restored=service.restore_chapter_version(adopted.run_id,version["id"],adopted.revision)
    calls=len(service.provider.calls)
    assert body_sections(service._artifact_text(restored,"body"))[1]==GOOD
    assert service.export_simple_story(restored.run_id).status=="completed"
    assert len(service.provider.calls)==calls
