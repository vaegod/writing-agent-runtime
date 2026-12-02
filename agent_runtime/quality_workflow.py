"""Quality acceptance around generation, repair, and final export."""
import json
import re

from .models import utc_now
from .story_state import body_sections, text_hash
from .writing_quality import inspect_chapter, inspect_document, audit_semantic, quote_matches, WritingQualityError
from .text_generation import source_excerpt


class QualityWorkflowMixin:
    def _quality_context_fingerprint(self, state, number):
        chapters = body_sections(self._artifact_text(state,"body",allow_missing=True))
        return text_hash(json.dumps({"setting":self._artifact_text(state,"setting",allow_missing=True),
            "review_scope_version":3,
            "outline":self._artifact_text(state,"outline",allow_missing=True),
            "contract":self._narrative_contract(state),
            "prior":{str(n):text_hash(t) for n,t in chapters.items() if n<number}},ensure_ascii=False,sort_keys=True))

    @staticmethod
    def _review_issue_key(kind, report, issue):
        return text_hash(json.dumps({"kind":kind,"fingerprint":report["fingerprint"],
            "quote":issue["quote"],"reason":issue["reason"]},ensure_ascii=False,sort_keys=True))
    def _narrative_contract(self, state):
        return state.input.setdefault("narrative_contract", {"pov":"first_person", "narrator_name":""})

    def _quality_reject(self, state, store, pending, text, report):
        pending["repair_attempts"] = pending.get("repair_attempts", 0) + 1
        report = {**report, "rejected_text":text, "created_at":utc_now(), "raw_only":True}
        path = store.report_path(f"quality_rejected_{pending['id']}_{pending['repair_attempts']}")
        path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        pending.update(quality_feedback=report, text="", text_hash=text_hash(""), complete=False,
            syntax_complete=False, quality_state="rejected", segments=0)
        state.input["writing_quality_issue"] = {k:v for k,v in report.items() if k!="rejected_text"}
        store.save(state)
        store.event("chapter_quality_rejected",state,chapter=pending["number"],attempt=pending["repair_attempts"])
        if pending["repair_attempts"] > 2 or report.get("manual_review_required"):
            raise WritingQualityError("章节质量检查未通过，已停止自动修订。拒收稿已保存，已提交正文保持不变；请检查报告或放弃本轮草稿后重试。")

    def _recover_review_scope_draft(self,state,store,pending):
        feedback = pending.get("quality_feedback",{})
        text = feedback.get("rejected_text")
        if (pending.get("text") or not feedback.get("manual_review_required")
                or not feedback.get("unverified_issues") or not isinstance(text,str)
                or text_hash(text) != feedback.get("text_hash")):
            return
        if pending["fingerprint"] != self._simple_fingerprint(state):
            raise WritingQualityError("故事已变化，旧拒收草稿不能用于当前审查。")
        check = self._inspect_candidate(state,text,pending["number"],0,True)
        if not check["passed"]:
            return  # Objective failures still require actual prose repair.
        refunded = 0
        for attempt in range(1,pending.get("repair_attempts",0)+1):
            path = store.report_path(f"quality_rejected_{pending['id']}_{attempt}")
            if path.is_file():
                report = json.loads(path.read_text(encoding="utf-8"))
                if report.get("manual_review_required") and report.get("unverified_issues"):
                    refunded += 1
        pending.update(text=text,text_hash=text_hash(text),syntax_complete=True,complete=False,
            segments=1,char_count=check["chars"],quality_state="awaiting_review",scope_rechecked=True,
            repair_attempts=max(0,pending.get("repair_attempts",0)-refunded),review_feedback=feedback)
        pending.pop("quality_feedback",None)
        state.input.pop("writing_quality_issue",None)
        store.save(state)
        store.event("chapter_review_draft_recovered",state,chapter=pending["number"],
            invalid_review_rejections=refunded,model_calls=0)

    def _quality_semantic(self, state, store, pending, data):
        contract = self._narrative_contract(state)
        instruction = (
            "只审查review_target指定的本章candidate。candidate是唯一受审稿件，reference_only均不是受审对象。"
            "reference_only可能是旧稿或不完整摘录；其中的循环、截断和既有错误不能算作candidate的错误。"
            "对照已确认设定、前文事实及修订要求，检查本章视角、因果、重复与新行动。"
            "每项只引用candidate中一处逐字原句，不超过160字符，source必须为candidate，章号必须匹配目标。"
            "上下文对比写在reason中，禁止引用原稿、邻章或整段拼接文本作为quote。最多报告4项必要修正。"
            "不能因经营日常、习惯动作或职业身份推断时间倒流；此类判断必须有明确时间或行动冲突。"
            "单章只用BLOCK标注明确的视角切换、人物关系/确认事实矛盾、重大因果断裂或整段事件重复。"
            "回到同一地点、经营日常、少量近似台词、比喻/金句与文风改善、建议多交代背景，均列REVIEW，不阻止草稿进入整稿复审。"
            "已写‘饭馆现金’等明确来源时不能再以‘未交代资金来源’阻断。缺少明确冲突证据的主观判断只能列REVIEW。"
            "定向修订保留未要求改变的核心行动；去除旧错误、重复，或补足过程不等于改变主线。"
            "同一事件在前章已经完成，本章只能简述结果并推进新行动，不应换词完整复述。"
            "pov_detected只返回first_person或third_person；证据不足时说明需要复核，不强加物件、支线或羞辱场景。")
        while True:
            strict = bool(pending.get("scope_rechecked"))
            reference = {"usage":"只用于事实对照，不审查这些资料的完整性、重复或文风",
                "previous_chapter_tail":data.get("previous_chapter_tail","")[-2000:],
                "prior_chapters":data.get("previous_summaries",[])}
            if not strict:
                reference.update(original_chapter=source_excerpt(data.get("current_chapter","")),
                    next_chapter_reference=source_excerpt(data.get("next_chapter_text",data.get("next_chapter_summary",""))))
            cached = pending.get("semantic_audit",{})
            context_hash = self._quality_context_fingerprint(state,pending["number"])
            reusable = (cached.get("text_hash") == text_hash(pending["text"])
                and cached.get("context_hash") == context_hash
                and cached.get("fingerprint") == pending["fingerprint"]
                and cached.get("strict_scope") == strict)
            if reusable and audit_semantic(cached["payload"],pending["text"],contract,
                    number=pending["number"]).get("manual_review_required"):
                reusable = False  # An uncertain cached report must not trap explicit retries.
            payload = cached["payload"] if reusable else self._simple_json(state,f"chapter_quality_{pending['number']}",
                instruction + ("上一轮审稿引用未匹配本章，请重新定位candidate的原句，再独立审查；正文未修改。" if strict else ""),
                {"review_target":{"source":"candidate","chapter_number":pending["number"],
                     "complete":True,"text_hash":text_hash(pending["text"])},
                 "chapter_number":pending["number"],"candidate":pending["text"],"contract":contract,
                 "setting":data.get("setting",""),"chapter_goal":data.get("chapter"),
                 "revision_instruction":data.get("instruction",""),"reference_only":reference},
                {"passed":True,"pov_detected":contract["pov"],"summary":"string",
                 "issues":[{"source":"candidate","chapter_number":pending["number"],"severity":"BLOCK|REVIEW",
                     "quote":"exact short quote from candidate only","reason":"string","suggestion":"string"}]},
                skill_phase="revision",skill_names=("fanqie-hit-short-story",))
            verdict = audit_semantic(payload,pending["text"],contract,number=pending["number"])
            if pending["fingerprint"] != self._simple_fingerprint(state):
                raise WritingQualityError("故事在审查期间被修改，草稿与审查结果已保存，但不会覆盖原文。")
            pending["semantic_audit"] = {"payload":payload,"text_hash":text_hash(pending["text"]),
                "context_hash":context_hash,"fingerprint":pending["fingerprint"],"strict_scope":strict}
            path = store.report_path(f"quality_review_{pending['id']}_{state.model['response_count']}")
            path.write_text(json.dumps({"payload":payload,"verdict":verdict,"strict_scope":strict,"cached":reusable,
                "text_hash":text_hash(pending["text"])},ensure_ascii=False,indent=2),encoding="utf-8")
            if not verdict.get("manual_review_required"):
                break
            pending.update(complete=False,syntax_complete=True,quality_state="review_blocked",
                review_feedback=verdict)
            state.input["writing_quality_issue"] = {**verdict,"chapter_number":pending["number"],
                "review_error":True,"reason":"审稿证据未能核对当前章节，草稿已保留"}
            if not strict:
                pending["scope_rechecked"] = True
                store.save(state)
                store.event("chapter_review_scope_retry",state,chapter=pending["number"])
                continue
            store.save(state)
            raise WritingQualityError(f"第{pending['number']}章审稿引用无法核对，已停止并保留完整草稿。可继续重试审查；原稿未修改，未按无效意见重写。")
        if verdict["issues"]:
            references=data.get("previous_chapter_tail","")+"\n"+data.get("setting","")
            judge=self._simple_json(state,f"chapter_review_verdict_{pending['number']}",
                "独立核实审稿BLOCK的推论，不再审稿、不提出新问题。引用存在不等于意见成立。"
                "比较当前和前文的对象、行动、结果；建材投资与股票投资是不同事件，不能因都有前世记忆就说情节重复。"
                "同地点、日常动作、背景概述、少量口头禅/比喻/金句只列REVIEW；缺少硬证据的判定列DISMISS。"
                "只有明确视角、关系、确认事实冲突或整场事件重复才保留BLOCK，必须给对应上下文原句作为反证。"
                "不要把一句挂电话背景当成重演整场争吵，也不要求已明示饭馆现金的句子再次解释来源。",
                {"candidate":pending["text"],"claims":[{"index":i,**v} for i,v in enumerate(verdict["issues"])],
                 "previous_chapter":data.get("previous_chapter_tail",""),
                 "setting":data.get("setting",""),"chapter_goal":data.get("chapter")},
                {"verdicts":[{"index":0,"decision":"BLOCK|REVIEW|DISMISS","reason":"string",
                    "context_quote":"exact quote from previous_chapter or setting for BLOCK, otherwise empty"}]},
                skill_phase="revision",skill_names=("fanqie-hit-short-story",))
            rows=judge.get("verdicts")
            verdict_path=store.report_path(f"quality_verdict_{pending['id']}_{state.model['response_count']}")
            verdict_path.write_text(json.dumps(judge,ensure_ascii=False,indent=2),encoding="utf-8")
            if (not isinstance(rows,list) or len(rows)!=len(verdict["issues"])
                    or {r.get("index") for r in rows if isinstance(r,dict)}!=set(range(len(verdict["issues"])))
                    or any(r.get("decision") not in {"BLOCK","REVIEW","DISMISS"} or not isinstance(r.get("reason"),str)
                        or (r["decision"]=="BLOCK" and not quote_matches(r.get("context_quote"),references)) for r in rows)):
                verdict.setdefault("advisories",[]).extend(
                    {**issue,"review_status":"unconfirmed","reason":issue["reason"]+"（复核未提供可靠上下文证据，待整稿复审）"}
                    for issue in verdict["issues"])
                verdict["issues"]=[]
                verdict["passed"]=True
                verdict["provisional"]=True
                rows=[]
            original=verdict["issues"];confirmed=[]
            for row in rows:
                issue={**original[row["index"]],"adjudication":row}
                if row["decision"]=="BLOCK":confirmed.append(issue)
                else:verdict.setdefault("advisories",[]).append(issue)
            verdict["issues"]=confirmed
            verdict["passed"]=(not confirmed and verdict["pov_detected"]==contract["pov"]
                and (verdict.get("provisional") or not verdict.get("unverified_issues")))
            verdict["adjudicated"]=True
            store.event("chapter_review_adjudicated",state,chapter=pending["number"],
                confirmed=len(confirmed),advice=len(verdict.get("advisories",[])))
        verdict.update(chapter_number=pending["number"], text_hash=text_hash(pending["text"]),
            context_hash=self._quality_context_fingerprint(state,pending["number"]), created_at=utc_now())
        if not verdict["passed"]:
            self._quality_reject(state, store, pending, pending["text"], verdict)
            return False
        pending.update(complete=True, quality_state="accepted", semantic=verdict)
        state.input.setdefault("quality_by_text", {})[verdict["text_hash"]] = verdict
        if pending["operation"] == "draft":
            state.input.setdefault("chapter_quality", {})[str(pending["number"])] = verdict
        state.input.pop("writing_quality_issue", None)
        store.save(state)
        return True

    def _quality_patch(self,state,store,pending,data):
        feedback = pending.get("quality_feedback",{})
        base = feedback.get("rejected_text","")
        issues = feedback.get("issues",[])
        if not feedback.get("pov_detected") or not base or not issues or pending.get("patch_failed"):
            return None
        if not self._inspect_candidate(state,base,pending["number"],0,True)["passed"]:
            return None
        payload = self._simple_json(state,f"chapter_patch_{pending['number']}",
            "以candidate为唯一基稿，只修verified_issues对应的位置，不重写整章。"
            "每个edit的old必须是candidate中的连续原文，包含对应问题quote；可以扩展到问题所在的小段场景。"
            "删除完整重复场景时，用一两句结果承接即可。金句可直接删除。其它句段不改，不新增支线、人物或物件。"
            "相邻问题可合并为一项edit，issue_indices列出它覆盖的问题。edit之间不能重叠。"
            "只返回短编辑列表，old/new每项不超过1000字符。",
            {"candidate":base,"verified_issues":[{"index":i,**issue} for i,issue in enumerate(issues)],
             "chapter_goal":data.get("chapter"),"contract":self._narrative_contract(state)},
            {"edits":[{"issue_indices":[0],"old":"exact contiguous snippet from candidate","new":"minimal replacement or empty"}]},
            skill_phase="revision",skill_names=("fanqie-short-story",))
        edits=payload.get("edits")
        if not isinstance(edits,list) or not 1<=len(edits)<=6:
            raise WritingQualityError("局部修订回复缺少编辑列表，基稿已保留。")
        spans=[]
        covered=set()
        for edit in edits:
            indexes=edit.get("issue_indices") if isinstance(edit,dict) else None
            old=edit.get("old") if isinstance(edit,dict) else None
            new=edit.get("new") if isinstance(edit,dict) else None
            if (not isinstance(indexes,list) or not indexes or any(type(i) is not int or not 0<=i<len(issues) for i in indexes)
                    or not isinstance(old,str) or not old or len(old)>1000
                    or not isinstance(new,str) or len(new)>1000
                    or any(not quote_matches(issues[i]["quote"],old) for i in indexes)):
                pending["patch_failed"]=True
                store.save(state)
                raise WritingQualityError("局部修订无法定位对应原句，基稿已保留；重试会采用完整修订。")
            positions=[i for i,char in enumerate(base) if not char.isspace()]
            compact="".join(base[i] for i in positions)
            needle=re.sub(r"\s","",old)
            matches=[m.start() for m in re.finditer(re.escape(needle),compact)] if needle else []
            if len(matches)!=1:
                pending["patch_failed"]=True
                store.save(state)
                raise WritingQualityError("局部编辑原句不唯一或不存在，基稿已保留。")
            start=positions[matches[0]]
            end=positions[matches[0]+len(needle)-1]+1
            spans.append((start,end,new))
            covered.update(indexes)
        spans.sort()
        if covered!=set(range(len(issues))) or any(a[1]>b[0] for a,b in zip(spans,spans[1:])):
            raise WritingQualityError("局部编辑重叠或遗漏问题，基稿已保留。")
        result=base
        for start,end,new in reversed(spans):
            result=result[:start]+new+result[end:]
        if pending["fingerprint"] != self._simple_fingerprint(state):
            raise WritingQualityError("故事在局部修订期间变化，编辑结果不能覆盖新内容。")
        store.event("chapter_local_patch_generated",state,chapter=pending["number"],edits=len(spans))
        return result

    def _inspect_candidate(self, state, text, number, target, complete):
        prior = body_sections(self._artifact_text(state,"body",allow_missing=True))
        nominal = max(100, round(state.input["target_chars"] / state.input["chapter_count"]))
        return inspect_chapter(text,number=number,target=nominal,complete=complete,
            contract=self._narrative_contract(state),prior=prior)

    def _require_candidate_quality(self, state, text, number):
        if not self.settings.writing_quality_checks:
            return
        report = self._inspect_candidate(state,text,number,0,True)
        if not report["passed"]:
            raise WritingQualityError("待提交章节未通过程序检查，拒绝写入正文。请放弃本轮草稿后重新生成。")
        semantic = state.input.get("quality_by_text",{}).get(text_hash(text),{})
        if (not semantic.get("passed") or semantic.get("chapter_number") != number
                or semantic.get("context_hash") != self._quality_context_fingerprint(state,number)):
            raise WritingQualityError("待提交草稿缺少对应版本的语义审查，拒绝写入正文。请放弃旧草稿后重新生成。")

    def _writing_quality(self, state, store, *, destination=None):
        body = self._artifact_text(state,"body",allow_missing=True)
        report = inspect_document(body,chapter_count=state.input["chapter_count"],
            target_chars=state.input["target_chars"],contract=self._narrative_contract(state))
        report["created_at"] = utc_now()
        automatic = state.input.get("automatic",{})
        if automatic.get("reports") and any(r.get("fingerprint") != self._automatic_fingerprint(state)
                for r in automatic["reports"].values()):
            automatic["review_stale"] = True
        path = store.report_path("revision_quality_latest" if destination is not None else "writing_quality_latest")
        path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        if destination is None:
            state.input["writing_quality"] = report
        else:
            destination["quality"] = report
        store.save(state)
        return report

    def _require_writing_quality(self, state, store, *, review_group=None):
        if not self.settings.writing_quality_checks:
            return
        report = self._writing_quality(state,store,destination=review_group)
        if not report["passed"]:
            raise WritingQualityError("稿件质量检查未通过：存在重复、篇幅异常或视角问题。请先修订并复核，再导出终稿；原文可在正文区查看。")
        automatic = review_group if review_group is not None else state.input.get("automatic",{})
        current = self._automatic_fingerprint(state)
        unresolved = []
        for kind, audit in automatic.get("reports",{}).items():
            if audit.get("fingerprint") == current:
                if any(not isinstance(i,dict) or i.get("severity") in {"BLOCK","FIX"}
                        for i in audit.get("unverified_issues",[])):
                    raise WritingQualityError("审稿包含无法核对原文的严重判断，请重新审稿或人工核查引用；当前报告不能用于确认终稿。")
                for index, issue in enumerate(audit["issues"]):
                    if issue["severity"] in {"BLOCK","FIX"} and not automatic.get("review_decisions",{}).get(self._review_issue_key(kind,audit,issue)):
                        unresolved.append({"kind":kind,"index":index,"issue":issue})
        if unresolved:
            report["semantic_blockers"] = unresolved
            store.save(state)
            raise WritingQualityError("审稿存在尚未处理的严重问题。请修订后重新审查，或逐项注明误报理由；不能直接确认终稿。")
        chapters=body_sections(self._artifact_text(state,"body",allow_missing=True))
        coverage=state.input.get("chapter_quality",{})
        chapter_reviewed=all(coverage.get(str(n),{}).get("passed") and not coverage[str(n)].get("provisional")
            and coverage[str(n)].get("text_hash")==text_hash(text)
            and coverage[str(n)].get("context_hash")==self._quality_context_fingerprint(state,n)
            for n,text in chapters.items())
        whole_reviewed=automatic.get("reports",{}).get("editorial",{}).get("fingerprint")==current if current else False
        if not chapter_reviewed and not whole_reviewed:
            raise WritingQualityError("当前稿缺少对应版本的语义审查，请先执行自动审稿，再确认终稿。")
