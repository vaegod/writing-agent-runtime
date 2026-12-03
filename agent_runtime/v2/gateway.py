from __future__ import annotations

import json
import os
import re
import random
import time
from pathlib import Path
from contextlib import contextmanager
from threading import Lock, local

from .primitives import encode, digest, Conflict
from .lifecycle import can_model
from .budget import BudgetLedger
from .chapter_retrieval import ChapterRetriever
from .response_contracts import ResponseContracts
from .trace import current_span_id

SKILLS = ("fanqie-hit-short-story", "fanqie-short-story", "story-fanqie-compliance")


class FormatError(Conflict):
    pass


from .model_format import parse_json, tokens, message_tokens, reasoning_allowance, structured_loop
from .prompting import COMMITTEE_SKILLS, PromptCompiler
from .model_transport import ModelTransport


def snapshot(root: Path, profiles, *, chapter_rag=False):
    files = {}
    for name in SKILLS:
        base = root / "skills" / name
        for path in [base / "SKILL.md", *sorted((base / "references").glob("*.md"))]:
            text = path.read_text(encoding="utf-8-sig")
            files[str(path.relative_to(root))] = dict(text=text, hash=digest(text))
    for name in ("本机规则.md", "投稿指南_腾讯文档_清洗版.md"):
        text = (root / name).read_text(encoding="utf-8-sig")
        files[name] = dict(text=text, hash=digest(text))
    result = dict(files=files, profiles=profiles)
    if chapter_rag:
        result["chapter_rag"] = True
    return result



class ParallelReviewSession:
    """Track live sibling reservations inside one workspace provider slot."""

    def __init__(self, gateway, job_id):
        self.gateway = gateway
        self.job_id = job_id
        self._active = set()
        self._lock = Lock()
        self.closed = False

    def register(self, call_id, owned):
        with self._lock:
            if self.closed:
                raise Conflict("审稿委员会会话已结束")
            self._active.add(call_id)
            owned.add(call_id)

    def is_live(self, call_id):
        with self._lock:
            return not self.closed and call_id in self._active

    def release(self, owned):
        with self._lock:
            self._active.difference_update(owned)

    def close(self):
        with self._lock:
            self.closed = True
            self._active.clear()


class Gateway(PromptCompiler, ModelTransport):
    def __init__(self, store, settings, transport=None):
        self.store, self.settings, self.transport = store, settings, transport
        self.ledger=BudgetLedger()
        self.chapter_retriever = ChapterRetriever.from_settings(store, settings)
        self.contracts=ResponseContracts()
        self._request_context = local()


    def defaults(self):
        # Keep the role split usable on a fresh database as well as in the
        # persisted V2 profile setting. Environment overrides support a
        # different account/model pair without changing the workflow.
        writer_model = os.getenv("AGENT_WRITER_MODEL", "Qwen/Qwen3.5-35B-A3B").strip()
        editor_model = os.getenv("AGENT_EDITOR_MODEL", "Qwen/Qwen3.5-122B-A10B").strip()

        def profile(model):
            prices = {
                # Current SiliconFlow public prices, RMB per million tokens.
                "deepseek-ai/DeepSeek-V3.2": (4.0, 6.0),
                "Qwen/Qwen3.5-35B-A3B": (0.4, 3.2),
                "Qwen/Qwen3.5-27B": (0.6, 4.8),
                "Qwen/Qwen3.5-122B-A10B": (0.8, 6.4),
                "Qwen/Qwen3.6-35B-A3B": (1.8, 10.8),
                "Qwen/Qwen3.6-27B": (3.0, 18.0),
                # SiliconFlow's peak-period price; off-peak is lower and
                # varies by time window.
                "deepseek-ai/DeepSeek-V4-Flash": (3.0, 9.0),
            }.get(model, (None, None))
            if model == "deepseek-ai/DeepSeek-V4-Flash":
                context_window = 1_000_000
            elif model.startswith("Qwen/Qwen3.5") or model.startswith("Qwen/Qwen3.6"):
                # Qwen3.6's native window is 262K; extended serving is
                # possible, but the native limit is the safe default here.
                context_window = 262_144
            else:
                context_window = 131072
            return dict(model=model, base_url=self.settings.base_url,
                        api_key_env="OPENAI_COMPATIBLE_API_KEY", context_window=context_window,
                        max_output=8192, pov_thinking_budget=2048,
                        input_price=prices[0], output_price=prices[1], verified=False)

        return dict(writer=profile(writer_model), editor=profile(editor_model))


    def call(self, job_id, op, task, payload, *, role="writer", json_mode=False, max_output=None,
             review_session=None):
        if review_session is not None:
            if (review_session.gateway is not self or review_session.job_id != job_id
                    or review_session.closed or task not in COMMITTEE_SKILLS):
                raise Conflict("无效的审稿委员会请求会话")
            owned = set()
            try:
                return self._call(job_id, op, task, payload, role=role, json_mode=json_mode,
                                  max_output=max_output, review_session=review_session, owned=owned)
            finally:
                review_session.release(owned)
        with self.provider_slot(job_id):
            return self._call(job_id,op,task,payload,role=role,json_mode=json_mode,max_output=max_output)

    @contextmanager
    def parallel_review(self, job_id):
        with self.provider_slot(job_id):
            review_session = ParallelReviewSession(self, job_id)
            try:
                yield review_session
            finally:
                review_session.close()

    @contextmanager
    def provider_slot(self,job_id):
        if self.transport is not None:
            yield
            return
        folder=self.settings.workspace_root/'.agent_v2'
        folder.mkdir(exist_ok=True)
        lock=open(folder/'model-call.lock','a+b')
        lock.seek(0,2)
        if lock.tell()==0:lock.write(b'0');lock.flush()
        acquired=False
        try:
            notified=False
            while not acquired:
                current=self.store.get('jobs',job_id)
                if current.get('control') in {'pause','cancel'} or current['status'] in {'paused','cancelled'}:
                    raise Conflict('模型请求排队已按作者要求停止，未新增调用用量')
                try:
                    lock.seek(0)
                    if os.name=='nt':
                        import msvcrt
                        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
                    else:
                        import fcntl
                        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    acquired=True
                except OSError:
                    if not notified:
                        with self.store.tx() as db:self.store.event(db,job_id,'model_queue_wait')
                        notified=True
                    time.sleep(.25)
            yield
        finally:
            if acquired:
                lock.seek(0)
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
                else:
                    import fcntl
                    fcntl.flock(lock,fcntl.LOCK_UN)
            lock.close()


    def _call(self, job_id, op, task, payload, *, role="writer", json_mode=False, max_output=None,
              review_session=None, owned=None):
        job = self.store.get("jobs", job_id)
        profile = job["snapshot"]["profiles"][role]
        output = min(max_output or profile["max_output"], profile["max_output"])
        parent_span = current_span_id()
        trace_actor = task if task.endswith("_critic") else role
        messages, manifest, profile = self.compile(job, role, task, payload, output)
        fingerprint = digest(dict(messages=messages, profile=profile, output=output, json_mode=json_mode))
        legacy_fingerprint = None
        def matches(saved):
            nonlocal legacy_fingerprint
            if saved['fingerprint'] == fingerprint:
                return True
            if task not in {'repair','repair_check'}:
                return False
            if legacy_fingerprint is None:
                old_messages, _, old_profile = self.compile(job, role, task, payload, output, compact=False)
                legacy_fingerprint = digest(dict(messages=old_messages,profile=old_profile,output=output,json_mode=json_mode))
            return saved['fingerprint'] == legacy_fingerprint
        for attempt in range(3):
            call_id = f"{job_id}:{op}:g{job.get('retry_generation',0)}:{attempt}"
            with self.store.tx() as db:
                if job.get("reuse_completed_calls"):
                    prefix=f"{job_id}:{op}:g"
                    for saved in db.execute("SELECT id,data FROM calls WHERE job_id=? ORDER BY rowid DESC",(job_id,)):
                        if not saved[0].startswith(prefix):
                            continue
                        previous=json.loads(saved[1])
                        if previous["status"]=="done" and matches(previous):
                            return previous["response"]
                row = db.execute("SELECT data FROM calls WHERE id=?", (call_id,)).fetchone()
                if row:
                    call = json.loads(row[0])
                    if not matches(call):
                        raise Conflict("重放请求内容发生变化，禁止复用其他版本响应")
                    if call["status"] == "done":
                        return call["response"]
                    if call["status"] in {"pending", "unknown"}:
                        raise Conflict("请求结果未知；已保留预算，请在运行记录确认是否重试（可能再次计费）")
                    if call["status"] == "error" and not call.get("retryable"):
                        raise Conflict(call.get("error", "请求失败，请检查模型配置"))
                    continue
                if self.transport is None:
                    if self.settings.remote_calls_disabled:
                        raise Conflict("当前处于离线模式，未发送模型请求")
                    if not os.getenv(profile["api_key_env"],"").strip():
                        raise Conflict("模型密钥环境变量未配置，未发送请求")
                current = self.store.get("jobs", job_id, db)
                if not can_model(current):
                    raise Conflict("任务控制请求已收到，停止新模型调用")
                unresolved = db.execute("SELECT id,json_extract(data,'$.status') FROM calls WHERE job_id=? AND "
                    "json_extract(data,'$.status') IN ('pending','unknown')", (job_id,)).fetchall()
                blocking_unknown = False
                for unresolved_id, status in unresolved:
                    if status == "pending" and review_session is not None and review_session.is_live(unresolved_id):
                        continue
                    generation = re.search(r':g(\d+):\d+$', unresolved_id)
                    explicitly_retried = (current.get('reuse_completed_calls') is True and generation
                        and int(generation[1]) < current.get('retry_generation', 0))
                    if not explicitly_retried:
                        blocking_unknown = True
                budget = current["budget"]
                thought_budget=reasoning_allowance(profile,task)
                reservation=self.ledger.reserve(budget,message_tokens(messages),output,thought_budget,profile)
                if blocking_unknown:
                    # reserve() is pure; this transaction persists neither the
                    # reservation nor a new call when an unknown request blocks it.
                    raise Conflict('本任务仍有结果未知的请求，已停止其他新增模型调用；请先核对或明确授权重试')
                reserve,cost=reservation.tokens,reservation.cost
                if reservation.extended:
                    self.store.event(db, job_id, "budget_extended", budget=budget)
                self.store.put("jobs", job_id, current, db)
                call = dict(id=call_id, job_id=job_id, status="pending", fingerprint=fingerprint,
                            role=role, task=task, model=profile["model"], manifest=manifest,
                            thinking_budget=thought_budget,
                            input_revision=current.get("revision"),messages=messages,
                            reserved_tokens=reserve, reserved_cost=cost, started=time.time())
                db.execute("INSERT INTO calls VALUES(?,?,?)", (call_id, job_id, encode(call)))
                self.store.trace_event(job_id, current["stage"], trace_actor, "model_started",
                    started_at=call["started"], span_id=call_id, parent_span_id=parent_span, db=db,
                    payload={"task": task, "model": profile["model"]})
                if review_session is not None:
                    # Register before commit so a visible pending row always
                    # has an owner. Releasing works even if commit fails.
                    review_session.register(call_id, owned)
            try:
                last_flush=[0.0]
                def on_chunk(partial,force=False):
                    now=time.monotonic()
                    if not force and now-last_flush[0]<1:
                        return
                    last_flush[0]=now
                    with self.store.tx() as progress_db:
                        call["partial_text"]=partial
                        self.store.put("calls",call_id,call,progress_db)
                        progress_job=self.store.get("jobs",job_id,progress_db)
                        progress_job["updated"]=time.time()
                        if task=="write":
                            prefix=payload.get("已生成正文",payload.get("已生成本章",""))
                            progress_job["partial"]=dict(chapter=payload.get("当前章节",{}).get("number"),
                                                         text=prefix+partial,complete=False)
                        self.store.put("jobs",job_id,progress_job,progress_db)
                        self.store.event(progress_db,job_id,"model_progress",call_id=call_id,chars=len(partial))
                self._request_context.on_chunk = on_chunk
                self._request_context.job_id = job_id
                try:
                    response = self.request(profile, messages, output, json_mode, task)
                finally:
                    self._request_context.job_id = None
                    self._request_context.on_chunk = None
            except Exception as exc:
                code = getattr(exc, "status_code", None)
                uncertain = code is None and not isinstance(exc, ValueError)
                retryable = code == 429 or (isinstance(code,int) and code >= 500)
                message = f"模型请求失败：{type(exc).__name__}" + (f" HTTP {code}" if code else "")
                from .request_stream import RequestStopped
                if isinstance(exc, RequestStopped):
                    message += '：' + str(exc)
                with self.store.tx() as db:
                    call.update(status="unknown" if uncertain else "error", retryable=retryable, error=message)
                    self.store.put("calls", call_id, call, db)
                    self._finish_model_trace(db, job, trace_actor, call, parent_span, time.time(),
                                             {"outcome": call["status"], "error_type": type(exc).__name__})
                if retryable and attempt < 2:
                    headers=getattr(getattr(exc,"response",None),"headers",{})
                    delay=(60 if code==429 else 2**attempt)+random.uniform(0,.25)
                    retry_after=headers.get("retry-after")
                    if retry_after:
                        try:
                            delay=float(retry_after)
                        except ValueError:
                            try:
                                from email.utils import parsedate_to_datetime
                                delay=parsedate_to_datetime(retry_after).timestamp()-time.time()
                            except (ValueError,TypeError):
                                pass
                    delay=max(0,min(60,delay))
                    with self.store.tx() as retry_db:
                        self.store.event(retry_db,job_id,'model_retry_wait',seconds=round(delay),http_status=code)
                    # Check pause/cancel while cooling down rather than issuing another request immediately.
                    while delay>0:
                        if self.store.get('jobs',job_id).get('control') in {'pause','cancel'}:
                            raise Conflict('重试等待已按作者要求停止')
                        step=min(1,delay)
                        time.sleep(step)
                        delay-=step
                    continue
                raise Conflict(message + ("；结果未知，重试可能再次计费" if uncertain else "")) from exc
            usage = response.get("usage", {})
            with self.store.tx() as db:
                call.update(status="done", response=response, finished=time.time())
                self.store.put("calls", call_id, call, db)
                current = self.store.get("jobs", job_id, db)
                self.ledger.settle(current["budget"],reservation,usage)
                self.store.put("jobs", job_id, current, db)
                self.store.event(db, job_id, "model_completed", call_id=call_id, usage=usage)
                self._finish_model_trace(db, job, trace_actor, call, parent_span, call["finished"],
                    {"outcome": "ok", "usage": {key:usage[key] for key in
                        ("prompt_tokens", "completion_tokens", "total_tokens") if key in usage}})
            return response
        raise Conflict("网络重试次数已耗尽，请检查供应商后恢复")

    def _finish_model_trace(self, db, job, actor, call, parent, at, payload):
        end = max(at, call["started"])
        self.store.trace_event(job["id"], job["stage"], actor, "model_finished", started_at=call["started"],
            ended_at=end, duration_ms=round((end-call["started"])*1000, 3),
            span_id=call["id"], parent_span_id=parent, db=db, payload=payload)

    def structured(self, job_id, op, task, payload, role="editor"):
        strict=True
        for repair in range(2):
            result = self.call(job_id, f"{op}:json{repair}", task, payload, role=role, json_mode=strict)
            if not result.get('text', '').strip() or result.get('finish_reason') is None:
                raise FormatError('模型未返回完整正文或结束标记，已保存响应，未自动重发')
            try:
                data,syntax_repaired=self.contracts.parse(result,task,payload)
                if syntax_repaired:
                    self.store.node_commit(job_id,f'{op}:json{repair}:syntax-repaired',
                        lambda db,j,b: (self.store.event(db,job_id,'json_syntax_repaired',task=task) or {'syntax_repaired':True}))
                return data
            except (ValueError, TypeError) as exc:
                if result.get('finish_reason')=='format_loop':
                    strict=False  # One bounded prompt-format repair for provider JSON loops.
                excerpt=re.sub(r"\s{3,}"," ",result["text"].strip())[:1000]
                payload = {**payload, "格式未通过原因":str(exc),"格式修复":"上次响应不是符合契约的完整JSON对象。重新独立核对当前输入，只返回JSON_CONTRACT指定的字段。上次响应片段只供诊断格式，不是有效结论，不得照抄或续写。使用紧凑JSON，完整闭合引号和括号；缩短重复说明，但不得遗漏核对项。", "上次响应片段":excerpt}
        raise FormatError("结构化响应修复失败，已保存响应，可检查后重试")

