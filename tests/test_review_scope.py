import json
import pytest
from agent_runtime.service import AgentError
from test_text_generation import reply

from agent_runtime.story_state import text_hash,body_sections
from agent_runtime.writing_quality import audit_semantic
from test_writing_quality import GOOD,LOOP,VOICE,prepared


def invalid_neighbor_review():
    return {"passed":False,"pov_detected":"first_person","summary":"误审邻章",
        "issues":[{"source":"candidate","chapter_number":1,"quote":LOOP,
            "reason":"参考章节出现循环","suggestion":"重写本章"}]}


def test_bad_neighbor_citation_triggers_audit_retry_without_prose_rewrite(tmp_path):
    service,state=prepared(tmp_path,judgments=[invalid_neighbor_review()])
    done=service.advance_stage(state.run_id)
    assert body_sections(service._artifact_text(done,"body"))[1]==GOOD
    assert service.provider.prose_calls==1 and service.provider.review_calls==2
    audit_calls=[c[-1]["content"] for c in service.provider.calls if '"pov_detected"' in c[-1]["content"]]
    first=json.loads(audit_calls[0].split("DATA:\n",1)[1].split("\nJSON_CONTRACT:",1)[0])
    second=json.loads(audit_calls[1].split("DATA:\n",1)[1].split("\nJSON_CONTRACT:",1)[0])
    assert first["review_target"]["chapter_number"]==1 and first["candidate"]==GOOD
    assert "original_chapter" in first["reference_only"]
    assert "original_chapter" not in second["reference_only"]
    assert "next_chapter_reference" not in second["reference_only"]


def test_wrong_source_and_wrong_chapter_are_rejected_even_when_quote_exists():
    issue={"source":"next_chapter","chapter_number":1,"quote":"我抄下两个号码",
        "reason":"错误对象","suggestion":"修改"}
    report={"passed":False,"pov_detected":"first_person","issues":[issue]}
    assert audit_semantic(report,GOOD,VOICE,number=1)["unverified_issues"]
    issue.update(source="candidate",chapter_number=2)
    assert audit_semantic(report,GOOD,VOICE,number=1)["unverified_issues"]


def test_oversized_stitched_quote_cannot_drive_automatic_rewrite():
    payload={"passed":False,"pov_detected":"first_person","issues":[
        {"quote":GOOD,"reason":"超长拼接证据","suggestion":"全文重写"}]}
    assert audit_semantic(payload,GOOD,VOICE,number=1)["manual_review_required"]


def test_legacy_rejected_review_draft_is_restored_and_reviewed_without_regeneration(tmp_path):
    service,state=prepared(tmp_path)
    state,store=service.repository.find(state.run_id)
    fingerprint=service._simple_fingerprint(state)
    request_key=text_hash(json.dumps({"operation":"draft","number":1,"author_instruction":"",
        "target_chars":300,"chapter_count":1},ensure_ascii=False,sort_keys=True))
    feedback={"passed":False,"issues":[],"unverified_issues":invalid_neighbor_review()["issues"],
        "manual_review_required":True,"rejected_text":GOOD,"text_hash":text_hash(GOOD),
        "raw_only":True}
    store.report_path("quality_rejected_legacy_1").write_text(json.dumps(feedback,ensure_ascii=False),encoding="utf-8")
    state.input["simple_text_pending"]={"id":"legacy","operation":"draft","number":1,
        "request_key":request_key,"fingerprint":fingerprint,"author_instruction":"",
        "text":"","text_hash":text_hash(""),"segments":0,"complete":False,"syntax_complete":False,
        "repair_attempts":1,"quality_feedback":feedback}
    store.save(state)
    done=service.advance_stage(state.run_id)
    assert body_sections(service._artifact_text(done,"body"))[1]==GOOD
    assert service.provider.prose_calls==0 and service.provider.review_calls==1


def test_legacy_rejected_draft_with_real_repetition_is_not_restored(tmp_path):
    service,state=prepared(tmp_path)
    state,store=service.repository.find(state.run_id)
    bad="\n".join([LOOP]*9)
    pending={"id":"bad","number":1,"text":"","fingerprint":service._simple_fingerprint(state),
        "quality_feedback":{"manual_review_required":True,"unverified_issues":[{}],
            "rejected_text":bad,"text_hash":text_hash(bad)}}
    service._recover_review_scope_draft(state,store,pending)
    assert pending["text"]==""


def test_valid_issues_can_be_repaired_while_unverified_issues_are_not_used(tmp_path):
    verified={"source":"candidate","chapter_number":1,"quote":"我抄下两个号码",
        "reason":"应由负责人完成登记以承接已确认安排","suggestion":"让负责人抄写"}
    wrong={"source":"next_chapter","chapter_number":2,"quote":LOOP,
        "reason":"邻章循环不属于本章","suggestion":"添加无关人物"}
    mixed={"passed":False,"pov_detected":"first_person","issues":[verified,wrong]}
    report=audit_semantic(mixed,GOOD,VOICE,number=1)
    assert not report["manual_review_required"] and not report["passed"]
    assert report["issues"]==[verified] and report["unverified_issues"]==[wrong]
    fixed=GOOD.replace("我抄下两个号码","负责人抄下两个号码")
    service,state=prepared(tmp_path,drafts=[GOOD,fixed],judgments=[mixed])
    done=service.advance_stage(state.run_id)
    assert body_sections(service._artifact_text(done,"body"))[1]==fixed
    patch=next(c[-1]["content"] for c in service.provider.calls if '"edits"' in c[-1]["content"])
    assert "添加无关人物" not in patch and "应由负责人完成登记" in patch


def test_explicit_review_retry_does_not_reuse_uncertain_cached_report(tmp_path):
    bad=invalid_neighbor_review()
    service,state=prepared(tmp_path,judgments=[bad,bad])
    with pytest.raises(AgentError):
        service.advance_stage(state.run_id)
    done=service.advance_stage(state.run_id,feedback="重试审查")
    assert body_sections(service._artifact_text(done,"body"))[1]==GOOD
    assert service.provider.prose_calls==1 and service.provider.review_calls==3


def test_editorial_advice_does_not_block_a_complete_chapter():
    payload={"passed":False,"pov_detected":"first_person","issues":[{
        "source":"candidate","chapter_number":1,"severity":"REVIEW","quote":"我抄下两个号码",
        "reason":"可以换一种表达","suggestion":"润色此句"}]}
    verdict=audit_semantic(payload,GOOD,VOICE,number=1)
    assert verdict["passed"] and not verdict["issues"] and verdict["advisories"]


def test_unmatched_style_suggestion_is_not_a_hard_error_or_rewrite_instruction():
    payload={"passed":False,"pov_detected":"first_person","issues":[{
        "severity":"REVIEW","quote":"不存在的风格意见","reason":"建议","suggestion":"润色"}]}
    verdict=audit_semantic(payload,GOOD,VOICE,number=1)
    assert verdict["passed"] and verdict["unverified_issues"] and not verdict["issues"]


def test_false_blocking_claim_is_adjudicated_without_rewriting_good_chapter(tmp_path):
    claim={"passed":False,"pov_detected":"first_person","issues":[{
        "severity":"BLOCK","quote":"我抄下两个号码","reason":"错误推断这是前章已完成动作","suggestion":"删除"}]}
    service,state=prepared(tmp_path,judgments=[claim])
    original=service.provider.chat
    def judge(messages,**kwargs):
        text=messages[-1]["content"]
        if '"verdicts"' in text:
            service.provider.calls.append(messages)
            return reply(json.dumps({"verdicts":[{"index":0,"decision":"DISMISS",
                "reason":"当前动作未在前章发生，属于新推进","context_quote":""}]},ensure_ascii=False))
        return original(messages,**kwargs)
    service.provider.chat=judge
    done=service.advance_stage(state.run_id)
    assert body_sections(service._artifact_text(done,"body"))[1]==GOOD
    assert service.provider.prose_calls==1 and service.provider.patch_calls==0


def test_unconfirmed_claim_can_enter_working_draft_but_cannot_export_without_whole_review(tmp_path):
    claim={"passed":False,"pov_detected":"first_person","issues":[{
        "severity":"BLOCK","quote":"我抄下两个号码","reason":"缺乏证据的阻断","suggestion":"改"}]}
    service,state=prepared(tmp_path,judgments=[claim])
    original=service.provider.chat
    def unsupported(messages,**kwargs):
        if '"verdicts"' in messages[-1]["content"]:
            return reply(json.dumps({"verdicts":[{"index":0,"decision":"BLOCK","reason":"猜测","context_quote":"不存在的上下文"}]},ensure_ascii=False))
        return original(messages,**kwargs)
    service.provider.chat=unsupported
    done=service.advance_stage(state.run_id)
    assert done.input["chapter_quality"]["1"]["provisional"]
    with pytest.raises(ValueError,match="语义审查"):
        service.export_simple_story(state.run_id)
