from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import time
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

from ..config import load_settings
from .store import Store, Conflict, digest, encode
from .gateway import Gateway, snapshot, reasoning_allowance
from .engine import normalize_plan
from .maintenance import complete_rewrite
from .job_service import JobService, DecisionCommand
from .lifecycle import BUSY, can_export
from .story_graph import StoryGraphRepository
from .offline_check import check_manuscript
from .batch_edit import BatchEdits
from .trace import QUIESCENT


_EVENT_PAGE_SIZE = 300
_MAX_EVENT_ID = (1 << 63) - 1
_EVENT_POLL_SECONDS = 0.25
_EVENT_HEARTBEAT_SECONDS = 10.0
_EVENT_DRAIN_SECONDS = 2.0


class Brief(BaseModel):
    premise: str = Field(min_length=1,max_length=12000)
    genre: str = ""
    pov: str = "第一人称"
    narrator_name: str = Field(default="",max_length=60)
    ending: str = ""
    constraints: str = ""
    author_notes: str = Field(default="",max_length=20000)
    chapter_count: int = Field(default=10,ge=1,le=50)
    target_chars: int = Field(default=12000,ge=100,le=18000)
    max_total_chars: int = Field(default=18000,ge=100,le=18000)
    length_tolerance: float = Field(default=.1,ge=0,le=.5,allow_inf_nan=False)
    scene_chars: int = Field(default=1600,ge=100,le=3000)
    # Chapter length is optional. The current project contract controls the
    # complete manuscript (10 chapters, target 12k, maximum 18k); per-chapter
    # limits are opt-in for tasks that explicitly request them.
    chapter_min_chars: int | None = Field(default=None,ge=100,le=25000)
    chapter_max_chars: int | None = Field(default=None,ge=100,le=25000)

    @model_validator(mode="after")
    def chapter_range(self):
        if self.target_chars > self.max_total_chars:
            raise ValueError("全文目标字数不能超过全文上限")
        if self.chapter_min_chars is not None and self.chapter_max_chars is not None and self.chapter_min_chars > self.chapter_max_chars:
            raise ValueError("每章最少字数不能超过每章最多字数")
        if (self.chapter_min_chars is None) != (self.chapter_max_chars is None):
            raise ValueError("单章硬字数范围需要同时填写最少和最多字数")
        if self.chapter_min_chars is not None and (
                self.chapter_min_chars*self.chapter_count > self.max_total_chars or
                self.chapter_max_chars*self.chapter_count < self.target_chars*(1-self.length_tolerance)):
            raise ValueError("单章硬字数范围与全文目标或上限不相容，请调整篇幅或章节数")
        return self


class NewBook(BaseModel):
    title: str = Field(default="",max_length=100)
    brief: Brief


class Budget(BaseModel):
    base_calls: int = Field(default=40,ge=1,le=500)
    # None means there is no request-count ceiling. Token and cost limits
    # remain independent hard guards against runaway work.
    hard_calls: int | None = Field(default=None,ge=1,le=500)
    base_tokens: int = Field(default=1000000,ge=1000)
    # Token and cost values are tracked for reporting; None means no hard stop.
    hard_tokens: int | None = Field(default=None,ge=1000)
    hard_cost: float | None = Field(default=None,gt=0)

    @model_validator(mode="after")
    def limits(self):
        if self.hard_calls is not None and self.base_calls>self.hard_calls:
            raise ValueError("基础预算不能超过硬上限")
        if self.hard_tokens is not None and self.base_tokens>self.hard_tokens:
            raise ValueError("基础预算不能超过硬上限")
        return self


class ReviewTarget(BaseModel):
    chapter: int = Field(ge=1,le=50)
    source_revision: str = Field(min_length=1,max_length=100)
    quote: str = Field(min_length=1,max_length=2000)
    reason: str = Field(min_length=1,max_length=4000)


class JobRequest(BaseModel):
    expected_version: int
    kind: Literal["write","continue","revise","review","replan","compliance","refresh_memory"] = "write"
    instruction: str = ""
    idempotency_key: str = Field(min_length=8,max_length=160)
    budget: Budget = Field(default_factory=Budget)
    brief: Brief | None = None
    chapter_scope: list[int] | None = None
    review_mode: Literal["single", "committee"] = "single"
    review_scope: Literal["full", "local"] = "full"
    workflow: Literal['standard','review_revise_accept'] = 'standard'
    verification_targets: list[ReviewTarget] | None = None

    @model_validator(mode="before")
    @classmethod
    def legacy_review_scope(cls, value):
        if not isinstance(value, dict) or value.get("review_mode") not in ("full", "local"):
            return value
        value = dict(value)
        scope = value.pop("review_mode")
        if value.get("review_scope", scope) != scope:
            raise ValueError("审稿范围设置冲突")
        value["review_scope"] = scope
        return value


class RewriteRequest(BaseModel):
    expected_version: int
    confirmation: Literal["重写"]
    idempotency_key: str = Field(min_length=8,max_length=160)
    instruction: str = Field(default="保留当前故事设定，重新生成完整正文并执行有限审稿修订。",max_length=12000)
    budget: Budget = Field(default_factory=Budget)


class VersionRequest(BaseModel):
    expected_version: int


class AdoptRequest(VersionRequest):
    mode: Literal['reviewed', 'author_override'] = 'reviewed'
    reason: str = Field(default='', max_length=4000)


class Edit(VersionRequest):
    number: int = Field(ge=1)
    text: str = Field(min_length=1,max_length=100000)


class ChapterEdit(BaseModel):
    model_config = {'extra':'forbid'}
    number: int = Field(strict=True,ge=1,le=50)
    text: str = Field(min_length=1,max_length=100000)


class BatchPreview(VersionRequest):
    model_config = {'extra':'forbid'}
    source_revision: str = Field(min_length=1,max_length=100)
    edits: list[ChapterEdit] = Field(min_length=1,max_length=50)


class BatchSave(BatchPreview):
    preview_token: str = Field(pattern=r'^[a-f0-9]{64}$')


class FactDecision(VersionRequest):
    index: int = Field(ge=0)
    status: Literal["author_confirmed","rejected","character_speech"]


class MergeRequest(VersionRequest):
    groups: list[list[int]]


class MetadataRequest(VersionRequest):
    title: str = Field(min_length=1,max_length=100)
    lead: str = Field(max_length=3000)


class EditorialRevision(MetadataRequest):
    source_revision: str
    plan: dict
    chapters: list[dict]
    brief: Brief | None = None


class EditorialReview(VersionRequest):
    revision: str
    reviewer: str = Field(min_length=1, max_length=100)
    summary: str = Field(min_length=1, max_length=4000)
    chapters: list[dict]
    dimensions: list[dict]
    issue_decisions: list[dict]


class Decision(BaseModel):
    action: Literal["approve_outline","budget","retry_unknown","retry_error","replan","deliver_candidate","retry_failed_chapters","recheck_saved_repair","continue_revision","length_settings"]
    expected_version: int
    plan: dict | None = None
    brief: Brief | None = None
    budget: Budget | None = None


class Profile(BaseModel):
    model: str = Field(min_length=1)
    base_url: str = Field(pattern=r"^https?://")
    api_key_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    context_window: int = Field(default=131072,ge=8192)
    max_output: int = Field(default=8192,ge=256,le=131072)
    pov_thinking_budget: int = Field(default=2048,ge=128,le=8192)
    input_price: float | None = Field(default=None,ge=0,allow_inf_nan=False,description="人民币/百万输入token；未知时留空")
    output_price: float | None = Field(default=None,ge=0,allow_inf_nan=False,description="人民币/百万输出token；未知时留空")
    verified: bool = False


class Profiles(BaseModel):
    writer: Profile
    editor: Profile


def create_app(root=None):
    settings=load_settings(root)
    store=Store(settings.workspace_root)
    gateway=Gateway(store,settings)
    jobs=JobService(store)
    app=FastAPI(title="短故事工作台 V2")
    app.state.store=store

    @app.middleware("http")
    async def local_origin(request:Request,call_next):
        from urllib.parse import urlsplit
        origin=request.headers.get("origin")
        if origin and urlsplit(origin).netloc!=request.url.netloc:
            return JSONResponse(status_code=403,content={"detail":"只能从本地工作台操作"})
        return await call_next(request)

    @app.exception_handler(Conflict)
    async def conflict(_,exc):
        return JSONResponse(status_code=409,content={"detail":str(exc)})

    @app.exception_handler(KeyError)
    async def missing(_,exc):
        return JSONResponse(status_code=404,content={"detail":"对象不存在"})

    @app.exception_handler(ValueError)
    async def invalid(_,exc):
        return JSONResponse(status_code=422,content={"detail":str(exc)})

    @app.get("/api/health")
    @app.get("/api/v2/health")
    def health():
        worker=store.setting("worker",{})
        return dict(status="degraded" if worker.get("error") else "ok",runtime="v2",database="ok",worker_alive=time.time()-worker.get("heartbeat",0)<10,
                    worker=worker,api_pid=os.getpid())

    @app.get("/api/v2/books")
    def books():
        return [{k:v for k,v in b.items() if k not in {"legacy","issues","plan_history","brief_history"}} for b in store.all("books")]

    @app.post("/api/v2/books",status_code=201)
    def new_book(req:NewBook):
        return store.create_book(req.title,req.brief.model_dump())

    @app.get("/api/v2/books/{book_id}")
    def book(book_id:str):
        return store.projection(book_id)

    @app.get("/api/v2/books/{book_id}/story-graph")
    def story_graph(book_id:str,entity:str|None=None,hops:int=Query(default=1,ge=0,le=3),
                    before_chapter:int|None=Query(default=None,ge=1)):
        book=store.get("books",book_id)
        if before_chapter is not None and before_chapter>book["brief"]["chapter_count"]+1:
            raise ValueError("查询章节超过当前作品范围")
        source=book["candidate"] or book["accepted"]
        if not source:return dict(entities=[],relations=[],current_states=[],history=[])
        revision=store.get("revisions",source)
        return StoryGraphRepository(store).query(revision,book.get("plan") or {},book["brief"],
                                                entity,hops,before_chapter)

    @app.post("/api/v2/books/{book_id}/rewrite",status_code=202)
    def rewrite(book_id:str,req:RewriteRequest):
        profiles=store.setting("profiles",gateway.defaults())
        book,job,reused=store.reset_for_rewrite(
            book_id, req.expected_version, req.instruction, req.budget.model_dump(),
            req.idempotency_key, snapshot(settings.workspace_root,profiles,chapter_rag=settings.chapter_rag_enabled))
        job=complete_rewrite(store,settings,job["id"])
        book=store.get("books",book_id)
        return dict(book=book,job=public_job(job),reused=reused,
                    preserved=["brief","plan","title","lead"])

    @app.post("/api/v2/books/{book_id}/jobs",status_code=202)
    def new_job(book_id:str,req:JobRequest):
        profiles=store.setting("profiles",gateway.defaults())
        if req.kind=="replan" and req.brief is None:
            raise ValueError("重新规划需要新的创作要求")
        mode = req.review_mode
        if "review_mode" not in req.model_fields_set and req.review_scope == "full":
            mode = settings.review_mode
        job=store.create_job(book_id,req.expected_version,req.kind,req.instruction,
                         req.budget.model_dump(),req.idempotency_key,snapshot(settings.workspace_root,profiles,chapter_rag=settings.chapter_rag_enabled),
                         req.brief.model_dump() if req.brief else None,req.chapter_scope,mode,
                         [t.model_dump() for t in req.verification_targets] if req.verification_targets else None,
                         workflow=req.workflow,review_scope=req.review_scope)
        return public_job(job)

    @app.get("/api/v2/jobs/{job_id}")
    def job(job_id:str):
        return public_job(store.get("jobs",job_id))

    @app.get('/api/v2/jobs/{job_id}/workflow-result')
    def workflow_result(job_id: str):
        current=store.get('jobs',job_id)
        if current.get('workflow')!='review_revise_accept':
            raise HTTPException(404,'此任务不是整稿审改验收流程')
        return dict(job_id=job_id,status=current['status'],stage=current['stage'],
            phase=current.get('workflow_phase'),input_revision=current.get('workflow_input_revision'),
            result=current.get('workflow_result'),error=current.get('error'))

    @app.get('/api/v2/jobs/{job_id}/usage')
    def usage_summary(job_id: str):
        return store.usage_summary(job_id)

    @app.post("/api/v2/jobs/{job_id}/{action}")
    def control(job_id:str,action:str):
        if action not in {"pause","resume","cancel"}:
            raise HTTPException(404)
        return public_job(store.control(job_id,action))

    # Register decisions before generic control route so typed body handling wins.
    @app.post("/api/v2/jobs/{job_id}/decisions")
    def decision(job_id:str,req:Decision):
        command=DecisionCommand(req.action,req.expected_version,req.plan,
            req.brief.model_dump() if req.brief else None,req.budget.model_dump() if req.budget else None)
        return public_job(jobs.decide(job_id,command))

    # FastAPI matches routes in registration order.
    route=next(r for r in app.router.routes if getattr(r,"path","")=="/api/v2/jobs/{job_id}/{action}")
    app.router.routes.remove(route)
    app.router.routes.append(route)

    @app.get("/api/v2/jobs/{job_id}/events")
    async def events(job_id: str, request: Request,
                     after_id: int = Query(0, ge=0, le=_MAX_EVENT_ID),
                     after: int = Query(0, ge=0, le=_MAX_EVENT_ID)):
        header = request.headers.get("last-event-id") or "0"
        if not header.isascii() or not header.isdecimal() or len(header) > 19 or int(header) > _MAX_EVENT_ID:
            raise HTTPException(422, "Last-Event-ID 必须是有效的非负事件编号")
        cursor = max(after_id, after, int(header))
        initial = await asyncio.to_thread(store.stream_batch, job_id, cursor, _EVENT_PAGE_SIZE)
        if cursor and not initial[0] and initial[1] in QUIESCENT and not initial[3]:
            # EventSource treats 204 as a permanent stop for this subscription.
            return Response(status_code=204)

        async def stream():
            current = cursor
            batch = initial
            stopped_at = None
            heartbeat_at = time.monotonic() + _EVENT_HEARTBEAT_SECONDS
            while not await request.is_disconnected():
                items, status, stage, open_spans = batch
                for event in items:
                    current = event["id"]
                    yield f"id: {current}\ndata: {encode(event)}\n\n"
                now = time.monotonic()
                if status in QUIESCENT:
                    stopped_at = now if stopped_at is None else stopped_at
                    if len(items) < _EVENT_PAGE_SIZE and (not open_spans or now - stopped_at >= _EVENT_DRAIN_SECONDS):
                        # A compatible point event also covers jobs created before tracing was installed.
                        yield f"data: {encode(dict(kind='stream_closed', status=status, stage=stage, job_id=job_id))}\n\n"
                        return
                else:
                    stopped_at = None
                if now >= heartbeat_at:
                    yield ": heartbeat\n\n"
                    heartbeat_at = now + _EVENT_HEARTBEAT_SECONDS
                if len(items) < _EVENT_PAGE_SIZE:
                    await asyncio.sleep(_EVENT_POLL_SECONDS)
                try:
                    batch = await asyncio.to_thread(store.stream_batch, job_id, current, _EVENT_PAGE_SIZE)
                except KeyError:
                    return
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/v2/jobs/{job_id}/trace")
    def job_trace(job_id: str):
        return store.job_trace(job_id)

    @app.get("/api/v2/jobs/{job_id}/calls")
    def calls(job_id:str):
        return [c for c in store.all("calls") if c["job_id"]==job_id]

    @app.post("/api/v2/books/{book_id}/chapter-edits")
    def edit(book_id:str,req:Edit):
        return store.edit(book_id,req.expected_version,req.number,req.text)

    @app.get('/api/v2/books/{book_id}/offline-check')
    def offline_check(book_id:str):
        with store.read() as db:
            book=store.get('books',book_id,db)
            source=book['candidate'] or book['accepted']
            if not source:raise ValueError('尚无可检查的正文')
            return check_manuscript(book,store.get('revisions',source,db))

    @app.post('/api/v2/books/{book_id}/chapter-edits/preview')
    def batch_preview(book_id:str,req:BatchPreview):
        return BatchEdits(store).preview(book_id,req.expected_version,req.source_revision,
                                        [e.model_dump() for e in req.edits])

    @app.post('/api/v2/books/{book_id}/chapter-edits/batch')
    def batch_save(book_id:str,req:BatchSave):
        return BatchEdits(store).save(book_id,req.expected_version,req.source_revision,
                                     [e.model_dump() for e in req.edits],req.preview_token)

    @app.post("/api/v2/books/{book_id}/chapter-merges")
    def merge(book_id:str,req:MergeRequest):
        return store.merge(book_id,req.expected_version,req.groups)

    @app.post("/api/v2/books/{book_id}/metadata")
    def metadata(book_id:str,req:MetadataRequest):
        return store.metadata(book_id,req.expected_version,req.title,req.lead)

    @app.post('/api/v2/books/{book_id}/editorial-revisions')
    def editorial_revision(book_id: str, req: EditorialRevision):
        return store.books.editorial_revision(book_id, req.expected_version, req.source_revision,
            req.title, req.lead, req.plan, req.chapters, req.brief.model_dump() if req.brief else None)

    @app.post('/api/v2/books/{book_id}/editorial-reviews')
    def editorial_review(book_id: str, req: EditorialReview):
        return store.books.editorial_review(book_id, req.expected_version, req.revision,
            req.model_dump(exclude={'expected_version', 'revision'}))

    @app.get('/api/v2/books/{book_id}/acceptance')
    def acceptance(book_id: str):
        from .editorial import acceptance_state
        book = store.get('books', book_id)
        if not (book['candidate'] or book['accepted']):
            return dict(state='pending', reason='尚无正文')
        revision = store.get('revisions', book['candidate'] or book['accepted'])
        return acceptance_state(book, revision)

    @app.get("/api/v2/books/{book_id}/estimate")
    def estimate(book_id:str):
        b=store.get("books",book_id)
        revision=store.get("revisions",b["candidate"] or b["accepted"]) if b["candidate"] or b["accepted"] else {"chapters":[]}
        remaining=max(0,b["brief"]["chapter_count"]-len(revision["chapters"]))
        rebuild=len(revision["chapters"]) if b.get("memory_dirty") else 0
        from .control import writing_units
        profiles=store.setting('profiles',gateway.defaults())
        if b['plan']:
            units=sum(len(writing_units(c,b['brief'],profiles['writer']['max_output'])) for c in b['plan']['chapters'][len(revision['chapters']):])
        else:
            import math
            units=max(remaining,math.ceil(b['brief']['target_chars']/b['brief'].get('scene_chars',1600)))
        return dict(write_base=(0 if b['plan'] else 1)+units+remaining+1+b['brief']['chapter_count']+rebuild,
                    revise_one_round=3*len(revision['chapters'])+1+b['brief']['chapter_count']+rebuild,
                    note='按场景写作、章节记忆与逐章视角核对估算；不含替代候选、续写、格式修复、网络重试和第二轮改稿。')

    @app.post("/api/v2/books/{book_id}/facts")
    def fact_decision(book_id:str,req:FactDecision):
        return store.books.decide_fact(book_id,req.expected_version,req.index,req.status)

    @app.post("/api/v2/books/{book_id}/proposals/{revision}/adopt")
    def adopt(book_id:str,revision:str,req:AdoptRequest):
        return store.adopt(book_id,revision,req.expected_version,
            author_override=req.mode=='author_override', override_reason=req.reason)

    @app.post("/api/v2/books/{book_id}/versions/{revision}/restore")
    def restore(book_id:str,revision:str,req:VersionRequest):
        return store.restore(book_id,revision,req.expected_version)

    @app.get("/api/v2/books/{book_id}/versions/{revision}")
    def version(book_id:str,revision:str):
        result=store.get("revisions",revision)
        if result["book_id"]!=book_id:
            raise HTTPException(404)
        return result

    @app.post("/api/v2/books/{book_id}/proposals/{revision}/discard")
    def discard(book_id:str,revision:str,req:VersionRequest):
        return store.books.discard(book_id,revision,req.expected_version)

    @app.get("/api/v2/books/{book_id}/diff")
    def diff(book_id:str):
        view=store.projection(book_id)
        def lines(rev):
            if not rev:return []
            return [rev.get("title","")+"\n"+rev.get("lead","")+"\n"]+[f"{c['number']}\n{c['text']}\n" for c in rev.get("chapters",[])]
        return dict(text="".join(difflib.unified_diff("".join(lines(view["accepted"])).splitlines(True),
                         "".join(lines(view["candidate"])).splitlines(True),fromfile="正式稿",tofile="候选稿")))

    @app.post("/api/v2/books/{book_id}/exports")
    def export(book_id:str,req:VersionRequest):
        book=store.get("books",book_id)
        store.check(book,req.expected_version)
        if not book["accepted"]:
            raise Conflict("请先采纳完整候选")
        rev=store.get("revisions",book["accepted"])
        previous=store.setting(f"export:{book_id}")
        legacy_path=settings.story_root/f"v2_{book_id}"/"投稿包.md"
        if previous and previous.get("path"):
            path=Path(previous["path"]).resolve()
            if not path.is_relative_to(settings.story_root):
                raise Conflict("导出登记路径超出作品目录")
        elif legacy_path.exists():
            path=legacy_path
        else:
            label=re.sub(r'[<>:"/\\|?*\x00-\x1f]',"_",rev.get("title",book["title"]))[:48].strip(" ._") or "未命名"
            path=settings.story_root/f"v2_{book_id[:8]}_{label}"/"投稿包.md"
        path.parent.mkdir(parents=True,exist_ok=True)
        title=rev.get("title",book["title"]).strip("《》。！？!?，, ")
        text="\n".join([title,rev.get("lead",(book.get("plan") or {}).get("lead", "")),*[
            f"{c['number']}\n"+"\n".join(p.strip() for p in c["text"].splitlines() if p.strip()) for c in rev["chapters"]]])
        if path.exists():
            actual=digest(path.read_text(encoding="utf-8"))
            if actual!=digest(text) and (not previous or actual!=previous["hash"]):
                raise Conflict("导出文件已被外部修改。请将修改合入候选，并手动备份移开原文件后再导出，避免覆盖未导入内容。")
        with store.tx() as db:
            store.check(store.get("books",book_id,db),req.expected_version)
            if path.exists():
                actual=digest(path.read_text(encoding="utf-8"))
                if actual!=digest(text) and (not previous or actual!=previous["hash"]):
                    raise Conflict("文件在导出期间发生变化，请先核对外部修改")
            temp=path.with_suffix(".tmp")
            temp.write_text(text,encoding="utf-8")
            os.replace(temp,path)
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",(f"export:{book_id}",encode(dict(hash=digest(text),revision=rev["id"],path=str(path)))))
        return dict(path=str(path),text=text)

    @app.post("/api/v2/books/{book_id}/exports/force")
    def force_export(book_id:str,req:VersionRequest):
        """Export the latest candidate without adopting it as the formal draft.

        This is deliberately a separate endpoint and filename.  It is useful
        for saving an interrupted or disputed candidate for manual review, but
        it never changes accepted, candidate, task status, or review results.
        """
        with store.tx() as db:
            book=store.get("books",book_id,db)
            store.check(book,req.expected_version)
            if not can_export(store.active(db,book_id)):
                raise Conflict("当前仍有任务在执行，请先暂停到安全边界后再导出候选")
            if not book.get("candidate"):
                raise Conflict("当前没有可导出的候选稿")
            rev=store.get("revisions",book["candidate"],db)
            if rev.get("book_id")!=book_id or not rev.get("chapters"):
                raise Conflict("当前候选稿无正文，不能导出")
            label=re.sub(r'[<>:"/\\|?*\x00-\x1f]',"_",rev.get("title",book["title"]))[:48].strip(" ._") or "未命名"
            folder=settings.story_root/f"v2_{book_id[:8]}_{label}"
            path=folder/f"候选稿_未采纳_{rev['id'][:8]}.md"
            text="\n".join([rev.get("title",book["title"]).strip("《》。！？!?，, "),
                             rev.get("lead",(book.get("plan") or {}).get("lead", "")),
                             *[f"{c['number']}\n"+"\n".join(p.strip() for p in c["text"].splitlines() if p.strip()) for c in rev["chapters"]]])
            folder.mkdir(parents=True,exist_ok=True)
            if path.exists() and digest(path.read_text(encoding="utf-8"))!=digest(text):
                raise Conflict("强制导出文件已被外部修改，请先移开或备份原文件")
            temp=path.with_suffix(".tmp")
            temp.write_text(text,encoding="utf-8")
            os.replace(temp,path)
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",(f"force-export:{book_id}:{rev['id']}",encode(dict(hash=digest(text),revision=rev["id"],path=str(path)))))
            return dict(path=str(path),text=text,forced=True,formal=False,revision=rev["id"],
                        warning="这是未采纳候选稿，可能仍包含未完成修订、篇幅偏差或审稿问题，不能视为正式终稿。")

    @app.post("/api/v2/books/{book_id}/issues/{issue_id}/retain")
    def retain(book_id:str,issue_id:str,req:VersionRequest):
        with store.tx() as db:
            book=store.get("books",book_id,db)
            store.check(book,req.expected_version)
            if not any(issue['id']==issue_id for issue in book['issues']):
                raise KeyError(issue_id)
            for issue in book["issues"]:
                if issue["id"]==issue_id:
                    if issue["status"]=="invalid":
                        raise Conflict("无效意见已经排除，不需要设置保留")
                    source=store.get("revisions",issue["revision"],db)
                    target=store.get("revisions",book["candidate"] or book["accepted"],db)
                    if source["hash"]!=target["hash"] or (issue.get("requirements_hash") and issue["requirements_hash"]!=digest(book["brief"])) or (issue.get("plan_hash") and issue["plan_hash"]!=digest(book["plan"])):
                        raise Conflict("这条意见针对旧版本，请重新审稿后处理")
                    issue["status"]="retained"
                    record=dict(quote=issue.get("quote"),category=issue.get("category"))
                    decisions=book.setdefault("retained_issues",[])
                    if record not in decisions:
                        decisions.append(record)
                    # A queued/running repair must also observe this decision.
                    for job in store.active(db,book_id):
                        for active_issue in job.get('issues',[]):
                            if active_issue.get('quote')==record['quote'] and active_issue.get('category')==record['category']:
                                active_issue['status']='retained'
                        store.put('jobs',job['id'],job,db)
            book["version"]+=1
            store.put("books",book_id,book,db)
        return book

    @app.get("/api/v2/model-profiles")
    def profiles():
        return store.setting("profiles",gateway.defaults())

    @app.put("/api/v2/model-profiles")
    def save_profiles(req:Profiles):
        value=req.model_dump()
        for role,p in value.items():
            if p["max_output"]>=p["context_window"]:
                raise ValueError("输出上限必须小于上下文窗口")
            if role=='editor' and p['max_output']+reasoning_allowance(p,'pov_review')>=p['context_window']:
                raise ValueError('编辑模型的输出与推理额度之和必须小于上下文窗口')
            p["verified"]=False
        store.save_setting("profiles",value)
        return value

    @app.post("/api/v2/shutdown")
    def shutdown():
        if any(j["status"]=="running" for j in store.all("jobs")):
            raise Conflict("请先暂停正在运行的任务")
        store.save_setting("shutdown",True)
        import threading
        threading.Timer(1,lambda:os.kill(os.getpid(),__import__('signal').SIGTERM)).start()
        return dict(status="stopping")

    @app.get("/api/runs")
    def legacy_runs():
        return [{k:v for k,v in b["legacy"].items() if k!="state"} for b in store.all("books") if b.get("legacy")]

    @app.get("/api/runs/{run_id}")
    def legacy_run(run_id:str):
        for book in store.all("books"):
            if (book.get("legacy") or {}).get("run_id")==run_id:
                return book["legacy"]["state"]
        raise HTTPException(404)

    @app.api_route("/api/runs/{path:path}",methods=["POST","PUT","PATCH","DELETE"])
    def readonly(path:str):
        raise HTTPException(410,"旧执行器已停用，请在 V2 作品页继续")

    static = Path(__file__).resolve().parents[1] / "static" / "v2"
    dist = settings.workspace_root / "frontend" / "dist"

    @app.api_route("/legacy", methods=["GET", "HEAD"], include_in_schema=False)
    def legacy_home(request: Request):
        return RedirectResponse(request.url_for("workbench-v2-legacy", path=""))

    app.mount("/legacy", StaticFiles(directory=static, html=True), name="workbench-v2-legacy")
    if (dist / "index.html").is_file():
        # The original HTML uses absolute asset URLs even under /legacy.
        def legacy_asset(request: Request):
            return FileResponse(static / Path(request.url.path).name)

        for asset in ("workbench.js", "workbench.css", "free-check.js", "favicon.svg"):
            app.add_api_route(f"/{asset}", legacy_asset, methods=["GET", "HEAD"], include_in_schema=False)
        app.mount("/", StaticFiles(directory=dist, html=True), name="workbench-v3")
    else:
        app.mount("/", StaticFiles(directory=static, html=True), name="workbench-v2")
    return app


def public_job(job):
    result = {k:v for k,v in job.items() if k not in {'snapshot','review_reuse','repair_progress'}}
    if job['status'] in {'candidate_ready','revision_incomplete'}:
        from .repair_policy import revision_outcome
        result['revision_result'] = revision_outcome(job)
    return result


app=create_app()
