"""Typed author decisions and transactional task transitions."""
import json
from copy import deepcopy
from dataclasses import dataclass
from .primitives import digest, Conflict
from .runtime_helpers import normalize_plan
from .lifecycle import TERMINAL, RESUMABLE, change
from .repair_policy import failed_chapters, begin_supplement
from .repair_policy import revision_outcome


@dataclass(frozen=True)
class DecisionCommand:
    action: str
    expected_version: int
    plan: dict | None = None
    brief: dict | None = None
    budget: dict | None = None


class JobService:
    def __init__(self,store):
        self.store=store

    def decide(self,job_id,req: DecisionCommand):
        if req.action not in {"approve_outline","budget","retry_unknown","retry_error","replan","deliver_candidate","retry_failed_chapters","recheck_saved_repair","continue_revision","length_settings"}:
            raise ValueError("不支持的任务操作")
        store=self.store
        with store.tx() as db:
            job=store.get("jobs",job_id,db)
            book=store.get("books",job["book_id"],db)
            store.check(book,req.expected_version)
            if job.get("rewrite_cleanup") and job["rewrite_cleanup"]["state"] != "done":
                raise Conflict("重写清理尚未完成，请用继续按钮重试清理")
            if req.action == 'continue_revision':
                from .workflow_resume import prepare_continuation
                prepare_continuation(store, db, job, book, req.budget)
                store.put('books', book['id'], book, db)
                store.put('jobs', job_id, job, db)
                return job
            if req.action=='length_settings':
                self.update_length(db,job,book,req.brief)
                store.put('books',book['id'],book,db)
                store.put('jobs',job_id,job,db)
                return job
            if req.action=='recheck_saved_repair':
                from .saved_repair import recheck_saved
                recheck_saved(store,db,job,book)
                store.put('books',book['id'],book,db)
                store.put('jobs',job_id,job,db)
                return job
            if req.action=='retry_failed_chapters':
                if job['status'] not in {'candidate_ready','revision_incomplete'}:
                    raise Conflict('只可对已停止的候选任务定向补救')
                if book['candidate']!=job['revision'] or book['accepted']==job['revision']:
                    raise Conflict('候选已变化或已采纳，不能补救旧任务')
                if any(j['id']!=job_id for j in store.active(db,book['id'])):
                    raise Conflict('该作品已有其他未结束任务')
                chapters=failed_chapters(job)
                if not chapters:
                    raise Conflict('没有可补救的失败章节，或每章一次补救已用完')
                begin_supplement(job,chapters)
                change(job,status='queued',error=None,control=None)
                store.event(db,job_id,'chapter_supplement_started',chapters=chapters)
                store.put('jobs',job_id,job,db)
                return job
            if job["status"] in TERMINAL:
                raise Conflict("任务已结束，请创建新任务，旧调用记录继续保留")
            if job["status"]=="running":
                raise Conflict("请先暂停到安全边界")
            if req.action=="approve_outline":
                if job["stage"]!="approve":
                    raise Conflict("当前没有待确认大纲")
                if req.plan:
                    book["plan"]=normalize_plan(req.plan,book["brief"])
                    book["title"]=book["plan"].get("title") or book["title"]
                    book["version"]+=1
                from .editorial import plan_problems
                if problems := plan_problems(book.get('plan'), book['brief']):
                    raise Conflict('大纲核心结果的前提仍有缺口：' + '；'.join(problems))
                change(job,stage="write",status="queued")
            elif req.action=="budget":
                if not req.budget:
                    raise ValueError("缺少预算")
                budget=req.budget
                if budget.get("hard_cost") is not None and not job["budget"].get("cost_known"):
                    raise Conflict("本任务创建时没有完整单价，不能把未知历史费用当作零；请对新任务配置费用上限")
                if ((budget["hard_calls"] is not None and budget["hard_calls"]<job["budget"]["calls"]) or
                    (budget["hard_tokens"] is not None and budget["hard_tokens"]<job["budget"]["tokens"])):
                    raise Conflict("新预算不能低于已经使用的额度")
                job["budget"].update(budget)
            elif req.action=="replan":
                if not req.brief:
                    raise ValueError("缺少新的创作要求")
                rev=store.get("revisions",job["revision"],db) if job["revision"] else {"chapters":[]}
                if req.brief['chapter_count']<len(rev["chapters"]):
                    raise Conflict("新章节数少于已写章节，需要明确的合并重构，不能自动删除正文")
                book["brief_history"].append(book["brief"])
                store.archive_writing(job,'作者调整创作要求后，未完成章节需要按新计划推进')
                book["brief"]=req.brief
                book["version"]+=1
                change(job,stage="plan",status="queued")
            elif req.action=="deliver_candidate":
                rev=store.get("revisions",job["revision"],db) if job["revision"] else {"chapters":[]}
                if len(rev["chapters"])!=book["brief"]["chapter_count"] or any(not c.get("complete") for c in rev["chapters"]):
                    raise Conflict("正文仍有未完成章节，不能跳过完整性要求")
                issue=dict(id=digest(job_id+"incomplete_review"),revision=job["revision"],chapter=0,paragraph=0,
                           quote="",category="审查未完成",status="pending",reason=job.get("error") or "作者选择提前交付现有候选",
                           suggestion="保留现有内容，由作者决定是否另行审稿")
                book["issues"].append(issue)
                change(job,stage="finish",status="queued",control=None)
            else:
                # Keep original call records and their reserved cost; retry gets a fresh call namespace.
                if job["status"] not in {"paused","recoverable_error"}:
                    raise Conflict("只有已暂停或失败任务可以重试")
                generation=f":g{job.get('retry_generation',0)}:"
                calls=[json.loads(r[0]) for r in db.execute("SELECT data FROM calls WHERE job_id=?",(job_id,))]
                if req.action=="retry_error" and any(generation in c["id"] and c["status"] in {"pending","unknown"} for c in calls):
                    raise Conflict("存在结果未知请求，请使用明确提示可能再次计费的重试操作")
                job["retry_generation"]=job.get("retry_generation",0)+1
                job["reuse_completed_calls"]=req.action=="retry_unknown"
                change(job,status="queued",error=None)
            store.put("books",book["id"],book,db)
            store.put("jobs",job_id,job,db)
        return job

    def update_length(self,db,job,book,brief):
        """Adjust acceptance parameters without a new model request or replan."""
        from .control import length_report
        if job['status'] not in {'candidate_ready','revision_incomplete'} or self.store.active(db,book['id']):
            raise Conflict('请先结束当前任务，再调整篇幅设置')
        if not brief:
            raise ValueError('缺少篇幅设置')
        if book['candidate']!=job['revision'] or book['accepted']==job['revision']:
            raise Conflict('请选用当前尚未采纳的候选任务')
        fields={'target_chars','max_total_chars','length_tolerance'}
        if any(brief.get(k)!=v for k,v in book['brief'].items() if k not in fields):
            raise Conflict('此操作只调整篇幅，不修改题材、身份或其他创作要求')
        old_hash=digest(book['brief'])
        book['brief_history'].append(deepcopy(book['brief']))
        book['brief']={**book['brief'],**{k:brief[k] for k in fields}}
        book['version']+=1
        revision=self.store.get('revisions',job['revision'],db)
        length=length_report(revision,book,job.get('chapter_scope'))
        pending=length['status'] in {'under','over'} or bool(length['chapters'])
        full=len(revision['chapters'])==book['brief']['chapter_count'] and all(c.get('complete') for c in revision['chapters'])
        new=self.store.revision(db,book,revision['chapters'],revision['facts'],job['id'],full and not pending)
        report=deepcopy(job.get('quality_report') or book.get('quality_report') or {})
        report.update(revision=new['id'],length=length,requirements_hash=digest(book['brief']),
            previous_requirements_hash=old_hash,requirements_change='length_settings_only')
        job['quality_report']=report
        job.setdefault('quality_history',[]).append(report)
        book['quality_report']=report
        job['length_pending']=length if pending else None
        job['revision_result']=revision_outcome(job)
        state='revision_incomplete' if pending or job['revision_result']['state']=='incomplete' else 'candidate_ready'
        change(job,revision=new['id'],status=state,error=None)
        job['notice']='篇幅已重新核对：全文'+str(length['actual_chars'])+'字'+('仍有篇幅偏差。' if pending else '符合当前篇幅要求。')+'文学修订的待核验意见保留。'
        self.store.event(db,job['id'],'length_settings_updated',revision=new['id'],length=length,body_unchanged=True)
