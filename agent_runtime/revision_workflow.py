"""Bounded whole-manuscript repair on a durable, isolated working copy."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import difflib
import json
from pathlib import Path
import uuid

from .models import utc_now
from .simple_workflow import numbered_blocks
from .story_state import body_sections, text_hash
from .text_generation import source_excerpt
from .writing_quality import inspect_document, quote_matches, WritingQualityError
from .duplicate_check import normalize


_BODY_VIEW = ContextVar("revision_body_view", default=None)
MAX_REVISION_ROUNDS = 2


def revision_reference(text, prior=None):
    """Compact a damaged input reference, never the actual manuscript."""
    seen,lines = set(),[]
    for line in text.splitlines():
        key=normalize(line)
        if len(key)>=12 and key in seen:
            continue
        if len(key)>=12:
            seen.add(key)
        lines.append(line)
    keys=[normalize(line) for line in lines]
    remove=set()
    for previous in (prior or {}).values():
        other=[normalize(line) for line in previous.splitlines()]
        for block in difflib.SequenceMatcher(None,other,keys,autojunk=False).get_matching_blocks():
            if block.size>=4 and sum(len(k) for k in keys[block.b:block.b+block.size])>=150:
                remove.update(range(block.b,block.b+block.size))
    return "\n".join(line for i,line in enumerate(lines) if i not in remove)


class RevisionWorkflowMixin:
    @contextmanager
    def _revision_body_view(self, state, text):
        revision = state.input["automatic_revision"]
        token = _BODY_VIEW.set({"run_id":state.run_id, "text":text,
            "source":revision["source_fingerprint"]})
        try:
            self._revision_source_guard(state)
            yield
        finally:
            _BODY_VIEW.reset(token)

    def _revision_source_guard(self, state):
        view = _BODY_VIEW.get()
        expected = view["source"] if view and view["run_id"] == state.run_id else state.input["automatic_revision"]["source_fingerprint"]
        token = _BODY_VIEW.set(None)
        try:
            if self._automatic_fingerprint(state) != expected:
                raise WritingQualityError("原稿或规划在自动修订期间变化，工作副本已保留；请放弃旧候选后重新修订。")
        finally:
            _BODY_VIEW.reset(token)

    def _revision_view_text(self, state, key):
        view = _BODY_VIEW.get()
        if key == "body" and view and view["run_id"] == state.run_id:
            self._revision_source_guard(state)
            return view["text"]
        return None

    def _revision_working_text(self, state):
        revision = state.input["automatic_revision"]
        path = Path(state.project_dir) / revision["working_path"]
        text = path.read_text(encoding="utf-8")
        transaction = revision.get("working_transaction")
        if transaction:
            if text_hash(text) not in {transaction["before_hash"],transaction["after_hash"]} or text_hash(transaction["body"]) != transaction["after_hash"]:
                raise WritingQualityError("待保存的修订章节校验失败。")
            return transaction["body"]
        if text_hash(text) != revision["working_hash"]:
            raise WritingQualityError("自动修订工作副本校验失败，拒绝继续或采用。")
        return text

    def _revision_recover_working(self,state,store):
        revision = state.input["automatic_revision"]
        transaction = revision.get("working_transaction")
        if not transaction:
            return
        body = self._revision_working_text(state)
        self._atomic_text(Path(state.project_dir)/revision["working_path"],body)
        revision["working_hash"] = transaction["after_hash"]
        revision["changes"][str(transaction["number"])] = transaction["change"]
        next(p for p in revision["plan"] if p["number"] == transaction["number"])["done"] = True
        revision.pop("working_transaction")
        state.input.pop("simple_text_pending",None)
        store.save(state)

    def _revision_start(self, state, store):
        previous = state.input.get("automatic_revision")
        if previous and previous["status"] in {"running","ready","blocked"}:
            self._revision_source_guard(state)
            return previous
        body = self._artifact_text(state,"body")
        identifier = uuid.uuid4().hex[:20]
        directory = store.agent_dir / "automatic_revision" / identifier
        directory.mkdir(parents=True, exist_ok=True)
        self._atomic_text(directory / "original.md",body)
        self._atomic_text(directory / "working.md",body)
        revision = {"id":identifier,"status":"running","round":0,"created_at":utc_now(),
            "source_fingerprint":self._automatic_fingerprint(state),
            "original_hash":text_hash(body), "working_hash":text_hash(body),
            "working_path":str((directory/"working.md").relative_to(Path(state.project_dir))),
            "original_path":str((directory/"original.md").relative_to(Path(state.project_dir))),
            "changes":{}, "reports":{}, "review_decisions":{},
            "source_reports":deepcopy(state.input.get("automatic",{}).get("reports",{}))}
        state.input["automatic_revision"] = revision
        store.save(state)
        store.event("automatic_revision_started",state,candidate_id=identifier)
        return revision

    def _revision_objective(self, state, text):
        return inspect_document(text,chapter_count=state.input["chapter_count"],
            target_chars=state.input["target_chars"],contract=self._narrative_contract(state))

    def _revision_issues(self, state, revision, report):
        issues = []
        for index, issue in enumerate(report["issues"]):
            number = issue.get("chapter_number")
            if number:
                issues.append({"id":f"machine_{index}","kind":"machine",**issue})
            elif issue["code"] == "missing_chapters":
                raise WritingQualityError("整稿章节缺失，请先完成写作再自动修订。")
        if not issues and any(i["code"] == "total_length" for i in report["issues"]):
            projected = report["chars"]
            target = state.input["target_chars"]
            nominal = round(target/state.input["chapter_count"])
            candidates = sorted(report["chapters"],key=lambda row:abs(row["chars"]-nominal),reverse=True)
            for row in candidates:
                if .8*target <= projected <= 1.3*target:
                    break
                if (projected<target and row["chars"]>=nominal) or (projected>target and row["chars"]<=nominal):
                    continue
                n = row["chapter_number"]
                issues.append({"id":f"machine_total_{n}","kind":"machine","chapter_number":n,
                    "reason":f"总篇幅偏离目标，本章由{row['chars']}调整到约{nominal}字符"})
                projected += nominal-row["chars"]
        current = self._automatic_fingerprint(state)
        for kind, audit in revision.get("reports",{}).items():
            if audit.get("fingerprint") != current:
                continue
            if not issues and any(not isinstance(i,dict) or i.get("severity") in {"BLOCK","FIX"}
                    for i in audit.get("unverified_issues",[])):
                raise WritingQualityError("整稿审查中仍有无法核对的严重引用，请人工核查或重新审稿。")
            for index, issue in enumerate(audit["issues"]):
                key = self._review_issue_key(kind,audit,issue)
                if issue["severity"] in {"BLOCK","FIX"} and key not in revision["review_decisions"]:
                    issues.append({"id":f"{kind}_{index}","kind":kind,**issue})
        return issues

    def _revision_plan(self, state, store):
        revision = self._revision_start(state,store)
        self._revision_recover_working(state,store)
        text = self._revision_working_text(state)
        with self._revision_body_view(state,text):
            report = self._revision_objective(state,text)
            # Only use reports that actually reviewed this working copy.
            if not revision["reports"] and revision["round"] == 0:
                current = self._automatic_fingerprint(state)
                revision["reports"] = {k:deepcopy(v) for k,v in revision["source_reports"].items()
                    if v.get("fingerprint") == current}
            issues = self._revision_issues(state,revision,report)
            semantic = [i for i in issues if i["kind"] != "machine"]
            decisions = []
            if semantic:
                payload = self._simple_json(state,"automatic_revision_plan",
                    "独立核实审稿问题，避免照着误报改稿。只返回每项issue_id的决策。"
                    "repair表示无需改变已确认核心设定即可局部修正；dismiss表示原文不存在该问题，给具体理由；"
                    "ask_author表示需要改变核心人物、叙述视角、结局方向或事实无法确定。"
                    "每项决策必须附evidence_quote，逐字引用正文、设定或大纲作为依据，不能只给笼统判断。"
                    "例如老板可以洗碗，不能因职业身份强加行为限制。不得增加证据物件、支线或羞辱场景来通过清单。",
                    {"issues":semantic,"body":text,"setting":self._artifact_text(state,"setting"),
                     "outline":self._artifact_text(state,"outline"),"narrative_contract":self._narrative_contract(state)},
                    {"decisions":[{"issue_id":"string","action":"repair|dismiss|ask_author",
                        "reason":"string","evidence_quote":"exact quote from body, setting or outline",
                        "instruction":"minimal chapter revision or empty"}]},
                    skill_phase="revision",skill_names=("fanqie-hit-short-story",))
                decisions = payload.get("decisions")
                wanted = {i["id"] for i in semantic}
                if (not isinstance(decisions,list) or len(decisions) != len(wanted)
                        or any(not isinstance(d,dict) or d.get("issue_id") not in wanted
                            or d.get("action") not in {"repair","dismiss","ask_author"}
                            or not isinstance(d.get("reason"),str) or len(d["reason"].strip())<10
                            or not quote_matches(d.get("evidence_quote"),text+"\n"+self._artifact_text(state,"setting")+"\n"+self._artifact_text(state,"outline"))
                            or not isinstance(d.get("instruction"),str) or len(d["instruction"])>3000 for d in decisions)
                        or len({d["issue_id"] for d in decisions}) != len(wanted)):
                    raise WritingQualityError("自动修订计划格式不完整，原稿未修改。")
                revision["last_decisions"] = decisions
                store.save(state)
            instructions = {}
            for issue in issues:
                number = issue.get("chapter_number")
                if issue["kind"] == "machine":
                    instructions.setdefault(number,[]).append(issue["reason"])
                    continue
                decision = next(d for d in decisions if d["issue_id"] == issue["id"])
                if decision["action"] == "dismiss":
                    audit = revision["reports"][issue["kind"]]
                    revision["review_decisions"][self._review_issue_key(issue["kind"],audit,issue)] = {
                        "reason":decision["reason"],"evidence_quote":decision["evidence_quote"],"source":"independent_revision_review",
                        "fingerprint":audit["fingerprint"],"created_at":utc_now()}
                    for finding in audit["issues"]:
                        if finding["quote"] == issue["quote"] and finding["reason"] == issue["reason"]:
                            finding["dismissal"] = revision["review_decisions"][self._review_issue_key(issue["kind"],audit,issue)]
                elif decision["action"] == "ask_author" or not number or issue.get("source","body") != "body":
                    revision["author_question"] = decision["reason"]
                    store.save(state)
                    raise WritingQualityError("自动修订需要作者判断："+decision["reason"])
                elif not decision["instruction"].strip():
                    raise WritingQualityError("修订计划缺少具体修改要求，原稿未修改。")
                else:
                    instructions.setdefault(number,[]).append(decision["instruction"])
            if not instructions:
                if not report["passed"]:
                    raise WritingQualityError("总篇幅仍偏离目标，请调整目标或具体修订范围。")
                if not revision["reports"].get("editorial"):
                    state.input["automatic"]["stage"] = "revision_editorial"
                else:
                    state.input["automatic"]["stage"] = "revision_confirmation"
                store.save(state)
                return
            if revision["round"] >= MAX_REVISION_ROUNDS:
                revision["status"] = "blocked"
                store.save(state)
                raise WritingQualityError("整稿自动修订已达到两轮上限，候选与原稿均已保留，请查看剩余问题。")
            nominal = round(state.input["target_chars"]/state.input["chapter_count"])
            revision["plan"] = [{"number":n,"instruction":
                "修正本章实际问题："+ "；".join(reasons) +
                f"。本章约{nominal}字符。保持确认的设定、人物关系、核心行动和结局方向；"
                "重复只保留必要的一次，短章补足行动与情绪过程；对照前后章衔接，不增加支线。",
                "done":False} for n,reasons in sorted(instructions.items())]
            revision["round"] += 1
            revision["status"] = "running"
            state.input["automatic"]["stage"] = "revision_writing"
            store.save(state)
            store.event("automatic_revision_planned",state,round=revision["round"],chapters=list(instructions))

    def _revision_write_one(self, state, store):
        revision = state.input["automatic_revision"]
        self._revision_recover_working(state,store)
        text = self._revision_working_text(state)
        plan = next((p for p in revision["plan"] if not p["done"]),None)
        if plan is None:
            revision["reports"] = {}
            state.input["automatic"]["stage"] = "revision_editorial"
            store.save(state)
            return
        number = plan["number"]
        budget = state.model["budget"]
        if budget.get("source") == "automatic" and revision.get("budget_reserved_round") != revision["round"]:
            remaining = sum(not p["done"] for p in revision["plan"])
            estimate = min(self.settings.run_max_calls,budget["attempts"]+3*remaining+8)
            if estimate > budget["max_calls"]:
                previous = budget["max_calls"]
                budget["max_calls"] = estimate
                state.input["simple_notice"] = f"自动预算已为剩余{remaining}个修订章及复审从{previous}次调整为{estimate}次，配置上限{self.settings.run_max_calls}次；已用次数不重置，手动预算不会自动提高。"
                store.event("revision_automatic_budget_reserved",state,previous=previous,max_calls=estimate,remaining=remaining)
            revision["budget_reserved_round"] = revision["round"]
            store.save(state)
        with self._revision_body_view(state,text):
            data = self._simple_context(state,number=number,editing=True)
            chapters = body_sections(text)
            data["current_chapter"] = revision_reference(chapters[number],{n:t for n,t in chapters.items() if n<number})
            data["reference_note"] = "当前旧稿参考已压缩完全重复的长句和与前章相同的整段文字，原稿文件未改动。不要复制旧稿的重复场景或段落。"
            data["previous_summaries"] = [{"number":n,"summary":source_excerpt(t)} for n,t in chapters.items() if n<number][-8:]
            next_plan = next((p for p in state.input["simple_plan"]["sections"] if p["number"]==number+1),None)
            data["next_chapter_text"] = ""
            data["next_chapter_summary"] = ""
            data["next_chapter_reserved"] = next_plan
            data["chapter"] = state.input["simple_plan"]["sections"][number-1]
            data["writing_scope"] = {"chapter_number":number,"goal":data["chapter"]["goal"],
                "next_chapter_must_not_be_written":next_plan,"target_chars":round(state.input["target_chars"]/state.input["chapter_count"])}
            data["instruction"] = plan["instruction"]
            content = self._simple_prose(state,store,number=number,operation="rewrite",
                instruction="定向修订当前章，只返回本章完整正文。前后章是已存在的事实，不能改动它们。"
                "与前章重复的整场事件应从本章删去，只简述已完成的结果；本章重点推进自己独有的新行动，不能只换词复述。"
                "只写writing_scope.goal，next_chapter_reserved的情节必须留到下一章，不得提前展开。"
                "达到writing_scope.target_chars附近时完成收束，不要抄写原章大段对话来凑字数。",data=data)
        self._revision_source_guard(state)
        blocks = numbered_blocks(text)
        blocks[number] = f"{number}\n{content}\n"
        after = "".join(blocks[n] for n in sorted(blocks))
        revision["working_transaction"] = {"before_hash":text_hash(text),"after_hash":text_hash(after),"body":after,
            "number":number,"change":{"chars":len(content),"round":revision["round"],
                "instruction":plan["instruction"],"text_hash":text_hash(content)}}
        store.save(state)
        self._revision_recover_working(state,store)
        store.event("automatic_revision_chapter_saved",state,chapter=number,round=revision["round"])

    def _revision_review(self, state, store, kind):
        revision = state.input["automatic_revision"]
        with self._revision_body_view(state,self._revision_working_text(state)):
            self._automatic_review(state,store,kind,report_group=revision)

    def _revision_finish(self, state, store):
        revision = state.input["automatic_revision"]
        with self._revision_body_view(state,self._revision_working_text(state)):
            self._require_writing_quality(state,store,review_group=revision)
            revision["final_fingerprint"] = self._automatic_fingerprint(state)
        if not revision["changes"]:
            # Independent review found false positives; no new prose to adopt.
            state.input["automatic"]["reports"] = revision["reports"]
            state.input["automatic"].setdefault("review_decisions",{}).update(revision["review_decisions"])
            revision["status"] = "dismissed"
            state.input["automatic"]["stage"] = "confirmation"
            store.save(state)
            return
        revision["status"] = "ready"
        state.phase,state.status = "submission","waiting_approval"
        state.input["automatic"].update(active=False,stage="revision_confirmation",
            reason="修订稿已通过检查，等待统一采用",review_stale=False)
        store.save(state)
        store.event("automatic_revision_ready",state,candidate_id=revision["id"])

    def revision_preview(self, run_id):
        state,_ = self.repository.find(run_id)
        revision = state.input.get("automatic_revision")
        if not revision:
            raise ValueError("当前任务没有自动修订候选。")
        text = self._revision_working_text(state)
        original = (Path(state.project_dir)/revision["original_path"]).read_text(encoding="utf-8")
        before,after = body_sections(original),body_sections(text)
        try:
            self._revision_source_guard(state)
            stale = False
        except ValueError:
            stale = True
        return {"id":revision["id"],"status":revision["status"],"round":revision["round"],
            "stale":stale,
            "quality":revision.get("quality"),"reports":revision.get("reports",{}),
            "chapters":[{"number":n,"before":before[n],"content":after[n],
                "diff":"\n".join(difflib.unified_diff(before[n].splitlines(),after[n].splitlines(),
                    fromfile="原稿",tofile="修订候选",lineterm=""))}
                for n in sorted(after) if before[n] != after[n]]}

    def _adopt_revision(self, state, store, identifier, expected_revision, export):
        if state.revision != expected_revision or state.input.get("automatic",{}).get("active"):
            raise ValueError("版本已变化或正在生成，请刷新后采用。")
        revision = state.input.get("automatic_revision")
        if not revision or revision["id"] != identifier or revision["status"] != "ready":
            raise ValueError("修订候选尚未通过整稿检查，不能采用。")
        self._revision_source_guard(state)
        body = self._revision_working_text(state)
        with self._revision_body_view(state,body):
            self._require_writing_quality(state,store,review_group=revision)
            if revision["final_fingerprint"] != self._automatic_fingerprint(state):
                raise ValueError("修订候选或审查上下文已变化，请重新审查。")
        original = self._artifact_text(state,"body")
        versions = []
        directory = store.agent_dir/"simple_versions"
        directory.mkdir(parents=True,exist_ok=True)
        old,new = numbered_blocks(original),numbered_blocks(body)
        for n in new:
            if old[n] == new[n]:
                continue
            content = body_sections(body)[n]
            vid = uuid.uuid4().hex[:20]
            version = {"id":vid,"chapter_number":n,"title":state.input["simple_plan"]["sections"][n-1]["title"],
                "summary":source_excerpt(content),"operation":"automatic_revision","created_at":utc_now(),
                "content_hash":text_hash(content),"path":f".agent/simple_versions/{vid}.json"}
            self._atomic_text(directory/f"{vid}.json",json.dumps({**version,"content":content},ensure_ascii=False))
            versions.append(version)
        transaction = {"before_hash":text_hash(original),"after_hash":text_hash(body),"body":body,
            "versions":versions,"revision_id":identifier,"export":export,
            "protected":{str(n):text_hash(old[n]) for n in old if old[n] == new[n]}}
        state.input["simple_batch_transaction"] = transaction
        store.save(state)
        return self._commit_automatic_revision(state,store)

    def _commit_automatic_revision(self, state, store):
        transaction = state.input["simple_batch_transaction"]
        self._check_cancel(state)
        current = self._artifact_text(state,"body")
        if text_hash(current) not in {transaction["before_hash"],transaction["after_hash"]}:
            raise ValueError("原稿在采用修订稿期间变化，拒绝覆盖。")
        if text_hash(current) == transaction["before_hash"]:
            self._revision_source_guard(state)
        if text_hash(transaction["body"]) != transaction["after_hash"]:
            raise ValueError("待采用修订稿校验失败。")
        for n,digest in transaction["protected"].items():
            if text_hash(numbered_blocks(transaction["body"])[int(n)]) != digest:
                raise ValueError("不在修订范围的章节被改动，拒绝采用。")
        for v in transaction["versions"]:
            saved = json.loads((Path(state.project_dir)/v["path"]).read_text(encoding="utf-8"))
            if text_hash(saved["content"]) != v["content_hash"]:
                raise ValueError("章节版本文件校验失败。")
        self._atomic_text(self._artifact_path(state,"body"),transaction["body"])
        revision = state.input["automatic_revision"]
        for v in transaction["versions"]:
            if not any(old["id"] == v["id"] for old in state.input["simple_versions"]):
                state.input["simple_versions"].append(v)
            state.draft["chapters"][str(v["chapter_number"])] = {
                "title":v["title"],"summary":v["summary"],"version_id":v["id"]}
            quality = state.input.get("quality_by_text",{}).get(v["content_hash"])
            if quality:
                state.input.setdefault("chapter_quality",{})[str(v["chapter_number"])] = quality
        automatic = state.input["automatic"]
        automatic.update(reports=deepcopy(revision["reports"]),review_stale=False,stage="done",
            active=False,reason="修订稿已采用",final_fingerprint=revision["final_fingerprint"])
        automatic.setdefault("review_decisions",{}).update(revision["review_decisions"])
        state.input["writing_quality"] = revision["quality"]
        state.input["simple_export_stale"] = True
        for kind, report in revision["reports"].items():
            path = store.reports_dir/f"{kind}_latest.md"
            self._atomic_text(path,self._automatic_report_text(kind,report))
            state.artifacts[f"automatic_{kind}"] = str(path.relative_to(Path(state.project_dir)))
        revision["status"] = "adopted"
        state.status,state.phase = "created","submission"
        state.input.pop("simple_batch_transaction")
        store.save(state)
        store.event("automatic_revision_adopted",state,candidate_id=revision["id"])
        return self._simple_export(state,store) if transaction["export"] else state

    def _discard_revision(self, state, store, expected_revision):
        if state.revision != expected_revision or state.input.get("automatic",{}).get("active") or state.status in {"running","cancelling"}:
            raise ValueError("请先暂停生成并刷新，再放弃候选。")
        transaction = state.input.get("simple_batch_transaction")
        if transaction:
            if text_hash(self._artifact_text(state,"body")) == transaction["after_hash"]:
                raise ValueError("正文已写入，请先恢复未完成的采用操作，再使用版本恢复。")
            state.input.pop("simple_batch_transaction")
        revision = state.input.get("automatic_revision")
        if revision and revision["status"] in {"running","blocked","ready"}:
            revision["status"] = "discarded"
            state.input.pop("simple_text_pending",None)
            state.input.pop("writing_quality_issue",None)
            state.status = "created"
            state.input["automatic"].update(stage="revision_requested",active=False,reason="已放弃修订候选，原稿保留")
            store.save(state)
            store.event("automatic_revision_discarded",state,candidate_id=revision["id"])
        return state
