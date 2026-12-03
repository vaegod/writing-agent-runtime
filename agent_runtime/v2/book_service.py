"""Author command application service, independent of FastAPI."""
import json
import time
from copy import deepcopy
from typing import Literal
from .primitives import uid, digest, encode, Conflict
from .lifecycle import ACTIVE, BUSY, RESUMABLE, TERMINAL, change, editable


class BookService:
    def __init__(self, store):
        self.store=store

    def decide_fact(self,book_id,expected,index,status):
        if status not in {"author_confirmed","rejected","character_speech"}:
            raise ValueError("不支持的事实决定")
        with self.store.tx() as db:
            book=self.store.get("books",book_id,db)
            self.store.check(book,expected)
            active=self.store.active(db,book_id)
            if not editable(active):
                raise Conflict("请先暂停任务，再确认故事事实")
            rev=self.store.get("revisions",book["candidate"] or book["accepted"],db)
            if not 0<=index<len(rev["facts"]):
                raise Conflict("事实列表已变化，请刷新")
            from .story import valid_fact
            if status=="author_confirmed" and not valid_fact({**rev["facts"][index],"status":"pending"},rev["chapters"]):
                raise Conflict("这条事实的原文或依赖已变化，请重新提取后确认")
            facts=list(rev["facts"])
            facts[index]={**facts[index],"status":status}
            new=self.store.revision(db,book,rev["chapters"],facts,"author_fact_decision",rev["complete"])
            for job in active:
                self.store.archive_writing(job,"作者调整故事事实后，未完成章节需要使用新上下文")
                job["revision"]=new["id"]
                self.store.put("jobs",job["id"],job,db)
            return new

    def discard(self,book_id,revision,expected):
        with self.store.tx() as db:
            book=self.store.get("books",book_id,db)
            self.store.check(book,expected)
            if self.store.active(db,book_id) or revision!=book["candidate"]:
                raise Conflict("请先结束任务，并选择最新候选")
            book["candidate"]=book["accepted"]
            if book["accepted"]:
                accepted=self.store.get("revisions",book["accepted"],db)
                book["title"]=accepted.get("title",book["title"])
                if book.get("plan"):
                    book["plan"]={**book["plan"],"title":book["title"],"lead":accepted.get("lead",book["plan"].get("lead",""))}
            book["memory_dirty"]=True
            book["version"]+=1
            self.store.put("books",book_id,book,db)
            return book

    def create_book(self, title, brief):
        book = dict(id=uid(), title=title or "未命名作品", brief=brief, brief_history=[], plan=None,
                    plan_history=[], accepted=None, candidate=None, version=0, created=time.time(), issues=[], legacy=None)
        with self.store.tx() as db:
            db.execute("INSERT INTO books VALUES(?,?)", (book["id"], encode(book)))
        return book


    def create_job(self, book_id, expected, kind, instruction, budget, idem, snapshot,
                   brief=None, chapter_scope=None,
                   review_mode: Literal["single", "committee", "full", "local"] = "single",
                   verification_targets=None, workflow='standard', *, review_scope=None):
        # Server profiles and the optimistic version may change after a response
        # is lost. Replay is bound to the author's request, not these snapshots.
        if review_mode in ('full', 'local'):
            if review_scope not in (None, review_mode):
                raise ValueError('审稿范围设置冲突')
            review_scope, review_mode = review_mode, 'single'
        if review_mode not in ('single', 'committee'):
            raise ValueError('不支持的审稿运行方式')
        review_scope = 'full' if review_scope is None else review_scope
        request = dict(book_id=book_id, kind=kind, instruction=instruction,
                       budget=budget, brief=brief,
                       chapter_scope=sorted(set(chapter_scope)) if chapter_scope else None)
        if review_mode == 'committee':
            request['review_strategy'] = review_mode
        if workflow not in {'standard', 'review_revise_accept'}:
            raise ValueError('不支持的审改流程')
        if workflow != 'standard':
            if kind != 'revise' or chapter_scope or review_scope != 'full' or verification_targets:
                raise ValueError('整稿审改验收需要完整范围的修订任务')
            request['workflow'] = workflow
        if review_scope not in ('full','local'):
            raise ValueError('不支持的修订验收范围')
        if review_scope=='local':
            if kind!='revise' or not chapter_scope or not instruction.strip():
                raise ValueError('局部验收需要明确修订章节和作者要求')
            request['review_mode']='local'
        if verification_targets:
            if kind!='review':
                raise ValueError('专项验收目标仅用于整稿审查任务')
            request['verification_targets']=verification_targets
        with self.store.tx() as db:
            row = db.execute("SELECT data FROM jobs WHERE idem=?", (idem,)).fetchone()
            if row:
                existing = json.loads(row[0])
                previous = existing.get("request")
                if previous is None:
                    previous = dict(book_id=existing["book_id"], kind=existing["kind"],
                                    instruction=existing["instruction"],
                                    budget={k:v for k,v in existing["budget"].items() if k.startswith(("base_", "hard_"))},
                                    brief=None, chapter_scope=existing.get("chapter_scope"))
                if existing.get("rewrite_from_settings") or previous != request:
                    raise Conflict("幂等键已用于其他请求")
                return existing
            book = self.store.get("books", book_id, db)
            self.store.check(book, expected)
            if chapter_scope and any(type(n) is not int or not 1<=n<=book["brief"]["chapter_count"] for n in chapter_scope):
                raise ValueError("修订范围包含不存在的章节")
            if self.store.active(db, book_id):
                raise Conflict("该作品已有未结束任务，请继续或取消原任务")
            priced=all(p.get("input_price") is not None and p.get("output_price") is not None for p in snapshot["profiles"].values())
            if budget.get("hard_cost") is not None and not priced:
                raise Conflict("启用费用上限前，请填写写作与编辑模型的人民币单价")
            if kind in {"revise", "review", "compliance","refresh_memory"} and not (book["candidate"] or book["accepted"]):
                raise Conflict("请先生成或导入正文")
            if kind=='review' and not book.get('plan'):
                raise Conflict('整稿审查需要已有章节计划，不能自动生成新大纲')
            if workflow != 'standard' and not book.get('plan'):
                raise Conflict('整稿审改验收需要已有大纲和完整正文')
            if kind == "replan":
                if brief is None:
                    raise ValueError("重新规划需要创作要求")
                rev=self.store.get("revisions",book["candidate"] or book["accepted"],db) if book["candidate"] or book["accepted"] else {"chapters":[]}
                if brief["chapter_count"] < len(rev["chapters"]):
                    raise Conflict("新章节数不能删除已写内容，请使用明确的合并重构")
                book["brief_history"].append(book["brief"])
                book["brief"]=brief
                book["version"]+=1
                self.store.put("books",book_id,book,db)
            job = dict(id=uid(), book_id=book_id, kind=kind, instruction=instruction, status="queued",
                       stage="plan" if not book["plan"] or kind=="replan" else ("review" if kind in {"revise", "review", "compliance"} else "write"),
                       budget={**budget, "calls":0, "tokens":0, "cost":0.0,"cost_known":priced}, snapshot=snapshot,
                       created=time.time(), updated=time.time(), control=None, round=0, issues=[],
                       base=book["accepted"], revision=book["candidate"] or book["accepted"], error=None,
                       request=request,
                       review_mode=review_mode,
                       chapter_scope=sorted(set(chapter_scope)) if chapter_scope else None)
            if workflow != 'standard':
                source = self.store.get('revisions', job['revision'], db)
                from .editorial import manuscript_problems, plan_problems
                if problems := manuscript_problems(book, source, check_length=False) + plan_problems(book['plan'], book['brief']):
                    raise Conflict('不能执行整稿审改验收：' + '；'.join(problems))
                job.update(workflow=workflow, workflow_input_revision=source['id'],
                    workflow_input_hash=source['hash'], workflow_phase='review')
            if verification_targets:
                from .runtime_helpers import paragraphs
                checked=[]
                for raw in verification_targets:
                    old=self.store.get('revisions',raw['source_revision'],db)
                    if old['book_id']!=book_id or not 1<=raw['chapter']<=len(old['chapters']):
                        raise Conflict('验收来源不属于当前作品或章节')
                    text=old['chapters'][raw['chapter']-1]['text']
                    locations=[i+1 for i,p in enumerate(paragraphs(text)) if raw['quote'] in p]
                    if text.count(raw['quote'])!=1 or len(locations)!=1:
                        raise Conflict('原问题引文必须唯一定位到来源章节')
                    checked.append(dict(id=uid(),chapter=raw['chapter'],paragraph=locations[0],quote=raw['quote'],
                        category='作者要求',reason=raw['reason'],suggestion=raw['reason'],origin='author',
                        revision=old['id'],before_hash=digest(text),protected=False))
                job['verification_targets']=checked
                previous = {i['id']: i for i in book.get('review_requirements', [])}
                previous.update({i['id']: deepcopy(i) for i in checked})
                book['review_requirements'] = list(previous.values())
            if kind=="revise" and chapter_scope and instruction.strip():
                source=self.store.get("revisions",job["revision"],db)
                if any(n>len(source["chapters"]) for n in chapter_scope):
                    raise Conflict("修订范围包含尚未写出的章节")
                # An explicit author edit is an instruction, not a defect that
                # first needs permission from an AI reviewer.
                issues=[dict(id=uid(),chapter=n,paragraph=1,quote=source["chapters"][n-1]["text"].splitlines()[0],
                             category="作者要求",reason=instruction,suggestion=instruction,status="confirmed",origin="author",
                             revision=source["id"]) for n in sorted(set(chapter_scope))]
                change(job,stage="repair",round=1,repair_queue=sorted(set(chapter_scope)),issues=issues)
                if review_scope=='local':
                    job['local_review_scope']=sorted(set(chapter_scope))
                    job['quality_report']=deepcopy(book.get('quality_report') or {})
                    job['notice']='仅定向修改指定章节并核对局部结果，整稿仍由作者决定是否另行审查。'
            if kind=="refresh_memory":
                source=self.store.get("revisions",job["revision"],db)
                if not book.get("plan") or not source["chapters"] or any(not c["text"].strip() for c in source["chapters"]):
                    raise Conflict("需要已有章节计划和非空正文才能整理故事状态")
                change(job,stage="extract",extract_chapter=1,
                    refresh_queue=list(range(1,len(source["chapters"])+1)),refresh_after="finish",
                    notice="只重新整理故事信息，正文保持原样；关系和状态仍由作者核对。")
            rebuild_all = kind=='revise' and chapter_scope and job['revision'] and set(chapter_scope)=={
                c['number'] for c in self.store.get('revisions',job['revision'],db)['chapters']}
            job['defer_memory_refresh']=bool(rebuild_all)
            if workflow=='standard' and kind not in {"refresh_memory","review"} and review_scope!='local' and book.get("memory_dirty") and job["revision"] and not rebuild_all:
                source=self.store.get("revisions",job["revision"],db)
                if source["chapters"]:
                    dirty=book.get('memory_dirty_chapters')
                    scope=sorted({n for n in dirty if type(n) is int and 1<=n<=len(source['chapters'])}) if dirty else list(range(1,len(source['chapters'])+1))
                    if scope:
                        change(job,refresh_after=job["stage"],stage="extract",extract_chapter=scope[0],refresh_queue=scope)
            if kind in {'review', 'revise', 'compliance', 'replan'}:
                book['review_epoch'] = book.get('review_epoch', 0) + 1
                book['version'] += 1
                self.store.put('books', book_id, book, db)
            if kind in {'write', 'continue'} and book.get('plan'):
                from .editorial import plan_problems
                if problems := plan_problems(book['plan'], book['brief']):
                    change(job, stage='approve', status='waiting_author', notice='；'.join(problems))
            db.execute("INSERT INTO jobs VALUES(?,?,?,?)", (job["id"], book_id, idem, encode(job)))
            self.store.index_job(db,job)
            self.store.event(db, job["id"], "job_created")
            return job


    def reset_for_rewrite(self, book_id, expected, instruction, budget, idem, snapshot):
        """Clear story content while preserving the current brief and plan.

        The reset and the new write job share one transaction. This makes the
        destructive action idempotent: a repeated browser click replays the
        existing rewrite job instead of clearing a newly started draft.
        """
        request = dict(book_id=book_id, kind="write", instruction=instruction,
                       budget=budget, brief=None, chapter_scope=None)
        with self.store.tx() as db:
            row = db.execute("SELECT data FROM jobs WHERE idem=?", (idem,)).fetchone()
            if row:
                existing = json.loads(row[0])
                previous = existing.get("request")
                if not existing.get("rewrite_from_settings") or previous != request:
                    raise Conflict("幂等键已用于其他请求")
                return self.store.get("books", book_id, db), existing, True

            book = self.store.get("books", book_id, db)
            self.store.check(book, expected)
            if not editable(self.store.active(db, book_id)):
                raise Conflict("请先暂停当前任务，等待调用保存后再重新创作")
            priced = all(p.get("input_price") is not None and p.get("output_price") is not None
                         for p in snapshot["profiles"].values())
            if budget.get("hard_cost") is not None and not priced:
                raise Conflict("启用费用上限前，请填写写作与编辑模型的人民币单价")

            job_rows = db.execute("SELECT id FROM jobs WHERE book_id=?", (book_id,)).fetchall()
            job_ids = [row[0] for row in job_rows]
            from .maintenance import cleanup_manifest
            cleanup = cleanup_manifest(self.store, db, book)
            cleanup["old_job_ids"] = job_ids
            revision_ids = [row[0] for row in db.execute("SELECT id FROM revisions WHERE book_id=?", (book_id,)).fetchall()]
            if job_ids:
                placeholders = ",".join("?" for _ in job_ids)
                db.execute(f"DELETE FROM calls WHERE job_id IN ({placeholders})", job_ids)
                db.execute(f"DELETE FROM job_trace_events WHERE job_id IN ({placeholders})", job_ids)
                db.execute(f"DELETE FROM events WHERE job_id IN ({placeholders})", job_ids)
                db.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", job_ids)
                db.execute(f"DELETE FROM job_index WHERE id IN ({placeholders})",job_ids)
                for job_id in job_ids:
                    db.execute("DELETE FROM operations WHERE id LIKE ?", (job_id + ":%",))
            if revision_ids:
                placeholders = ",".join("?" for _ in revision_ids)
                db.execute(f"DELETE FROM revisions WHERE id IN ({placeholders})", revision_ids)
                self.store.revisions.collect(db)
            for table in ("story_entities","story_relations"):
                db.execute(f"DELETE FROM {table} WHERE graph_id IN (SELECT id FROM story_graphs WHERE book_id=?)",(book_id,))
            db.execute("DELETE FROM story_graphs WHERE book_id=?",(book_id,))
            db.execute("DELETE FROM story_chunks WHERE book_id=?", (book_id,))
            db.execute("DELETE FROM story_retrieval_results WHERE book_id=?", (book_id,))
            db.execute("DELETE FROM story_chunk_vectors WHERE book_id=?", (book_id,))

            # The brief, plan, title and current lead are the preserved setting.
            book["brief_history"] = []
            book["plan_history"] = []
            book["issues"] = []
            book.pop("quality_report", None)
            book.pop("memory_dirty", None)
            book.pop("retained_issues", None)
            book.pop("legacy", None)
            book.pop("legacy_partial", None)
            book.update(accepted=None, candidate=None, version=book["version"] + 1)
            self.store.put("books", book_id, book, db)

            job = dict(id=uid(), book_id=book_id, kind="write", instruction=instruction,
                       status="cleanup_pending", stage="plan" if not book.get("plan") else "write",
                       budget={**budget, "calls": 0, "tokens": 0, "cost": 0.0, "cost_known": priced},
                       snapshot=snapshot, created=time.time(), updated=time.time(), control=None,
                       round=0, issues=[], base=None, revision=None, error=None,
                       request=request, chapter_scope=None, rewrite_from_settings=True, rewrite_cleanup=cleanup)
            db.execute("INSERT INTO jobs VALUES(?,?,?,?)", (job["id"], book_id, idem, encode(job)))
            self.store.index_job(db,job)
            self.store.event(db, job["id"], "rewrite_started", preserved=["brief", "plan", "title"])
            return book, job, False


    def control(self,job_id,action):
        with self.store.tx() as db:
            job=self.store.get("jobs",job_id,db)
            if job.get("rewrite_cleanup") and job["rewrite_cleanup"]["state"] != "done":
                if action != "resume" or job["status"] != "cleanup_error":
                    raise Conflict("重写清理尚未完成，请等待或重试清理")
                change(job,status="cleanup_pending",control=None,error=None,updated=time.time())
                self.store.put("jobs",job_id,job,db)
                self.store.event(db,job_id,"rewrite_cleanup_retry")
                return job
            if action=="resume":
                if job["status"] not in RESUMABLE:
                    raise Conflict("此任务当前不能恢复")
                change(job,status="waiting_author" if job["stage"]=="approve" else "queued",control=None,error=None)
            else:
                if job["status"] in TERMINAL:
                    raise Conflict("任务已结束")
                if job["status"]=="running":
                    job["control"]=action
                else:
                    change(job,status="cancelled" if action=="cancel" else "paused",control=None)
            job["updated"]=time.time()
            self.store.put("jobs",job_id,job,db)
            self.store.event(db,job_id,"control",action=action,status=job["status"])
            return job


    def archive_writing(self, job, reason):
        if job.get('writing_state'):
            job.setdefault('fragment_history',[]).append(dict(job['writing_state'],reason=reason,created=time.time()))
            job['writing_state']=None
            job.setdefault('warnings',[]).append(reason+'；已完成场景片段保留在运行记录，未覆盖正文。')


    def edit(self, book_id, expected, number, text):
        from .edit_impact import make_plan, prepare_facts, schedule
        if not text.strip():
            raise ValueError("正文不能为空")
        with self.store.tx() as db:
            book = self.store.get("books", book_id, db)
            self.store.check(book, expected)
            active=self.store.active(db,book_id)
            if not editable(active):
                raise Conflict("请先暂停到章节边界，再手动修改正文")
            old = self.store.get("revisions", book["candidate"] or book["accepted"], db)
            book_before=deepcopy(book)
            chapters = list(old["chapters"])
            if not 1 <= number <= len(chapters):
                raise ValueError("章节不存在")
            if chapters[number-1]['text']==text.strip():return old
            chapters[number-1] = dict(number=number, text=text.strip(), complete=True)
            plan=make_plan(book,old,chapters)
            facts=prepare_facts(old,chapters,plan)
            rev=self.store.revision(db, book, chapters, facts, source="author_edit", complete=old["complete"])
            schedule(self.store,db,book_before,old,book,rev,plan,active)
            for job in active:
                self.store.event(db,job["id"],"author_edit",chapter=number,revision=rev["id"])
            return rev


    def editorial_revision(self, book_id, expected, source_revision, title, lead, plan, chapters, brief=None):
        """Commit related plan, metadata and chapter edits as one immutable candidate."""
        from .runtime_helpers import normalize_plan
        if not title.strip():
            raise ValueError('标题不能为空')
        with self.store.tx() as db:
            book = self.store.get('books', book_id, db)
            self.store.check(book, expected)
            if self.store.active(db, book_id):
                raise Conflict('请先结束当前任务，再提交整稿修订')
            if source_revision != (book['candidate'] or book['accepted']):
                raise Conflict('整稿修订来源不是当前候选版本')
            old = self.store.get('revisions', source_revision, db)
            if old['book_id'] != book_id:
                raise Conflict('版本不属于当前作品')
            requirements = brief or book['brief']
            count = requirements['chapter_count']
            if any(type(c.get('number')) is not int for c in chapters) or [c.get('number') for c in chapters] != list(range(1, count + 1)) or any(not isinstance(c.get('text'), str) or not c['text'].strip() for c in chapters):
                raise Conflict('整稿修订必须按顺序提供全部非空章节')
            if len(plan.get('chapters', [])) != count:
                raise Conflict('修后大纲必须对应每个章节')
            updated_plan = normalize_plan({**plan, 'title': title.strip(), 'lead': lead.strip()}, requirements, [])
            book.setdefault('plan_history', []).append(deepcopy(book.get('plan')))
            if brief and brief != book['brief']:
                book.setdefault('brief_history', []).append(deepcopy(book['brief']))
            if book.get('quality_report'):
                book.setdefault('editorial_review_history', []).append(deepcopy(book['quality_report']))
            targets = {i['id']: i for i in [*book.get('editorial_targets', []), *book.get('issues', [])]}
            # Completed review jobs can still contain unverified author requirements.
            # Carry those into the final editorial audit instead of losing them on edit.
            for check in (book.get('quality_report') or {}).get('verifications', []):
                if check.get('issue_id') and check['issue_id'] not in targets:
                    targets[check['issue_id']] = dict(id=check['issue_id'], chapter=check['chapter'],
                        category=check.get('category', '作者要求'), status=check['status'],
                        revision=check.get('source_revision'), quote=check.get('quote', ''),
                        reason=check.get('reason', ''), origin='author_requirement_review')
            book['editorial_targets'] = list(targets.values())
            book.update(title=title.strip(), plan=updated_plan, brief=requirements,
                        issues=[], memory_dirty=True)
            book.pop('quality_report', None)
            prepared = [dict(number=c['number'], text=c['text'].strip(), complete=True) for c in chapters]
            return self.store.revision(db, book, prepared, [], 'assisted_editorial_revision', True)

    def editorial_review(self, book_id, expected, revision_id, audit):
        from .editorial import checked_audit
        with self.store.tx() as db:
            book = self.store.get('books', book_id, db)
            self.store.check(book, expected)
            if self.store.active(db, book_id):
                raise Conflict('审稿任务仍在执行，请等待完成后提交编辑验收')
            if revision_id != book['candidate']:
                raise Conflict('只能验收当前候选版本')
            revision = self.store.get('revisions', revision_id, db)
            report = checked_audit(book, revision, audit)
            book.setdefault('editorial_acceptance_history', []).append(report)
            book['editorial_acceptance'] = report
            book['version'] += 1
            self.store.put('books', book_id, book, db)
            return report

    def adopt(self, book_id, revision_id, expected, *, author_override=False, override_reason=''):
        with self.store.tx() as db:
            book = self.store.get("books", book_id, db)
            if book["accepted"] == revision_id:
                return book
            self.store.check(book, expected)
            if self.store.active(db, book_id):
                raise Conflict("当前任务尚未结束")
            rev = self.store.get("revisions", revision_id, db)
            if rev["book_id"] != book_id or revision_id != book["candidate"]:
                raise Conflict("只能采纳当前作品的最新候选")
            if not rev["complete"] or not rev["chapters"] or any(not c["text"].strip() or not c.get("complete") for c in rev["chapters"]):
                raise Conflict("候选仍有未完成正文")
            if len(rev["chapters"])!=book["brief"]["chapter_count"]:
                raise Conflict("候选章节数与当前计划不同，请先调整计划")
            from .editorial import acceptance_state, manuscript_problems
            acceptance = acceptance_state(book, rev)
            if author_override is True:
                if not isinstance(override_reason, str) or not override_reason.strip():
                    raise Conflict('作者带意见采纳必须填写原因，不能视为验收通过')
                if problems := manuscript_problems(book, rev, check_length=False):
                    raise Conflict('不能绕过正文完整性和硬上限：' + '；'.join(problems))
                mode = 'author_override'
            else:
                if acceptance['state'] != 'passed':
                    raise Conflict('当前候选尚未取得有效整稿验收；如作者决定带意见采纳，请使用单独的作者采纳入口')
                mode = 'reviewed'
            book.setdefault('adoption_history', []).append(dict(revision=revision_id, mode=mode,
                reason=override_reason.strip() if author_override is True else '当前版本整稿验收有效',
                acceptance=deepcopy(acceptance), created=time.time()))
            book["accepted"] = revision_id
            book["version"] += 1
            self.store.put("books", book_id, book, db)
            for row in db.execute("SELECT id,data FROM jobs WHERE book_id=?", (book_id,)).fetchall():
                job = json.loads(row[1])
                if job["status"] in {"candidate_ready","revision_incomplete"} and job["revision"] == revision_id:
                    job["status"] = "completed"
                    self.store.put("jobs", row[0], job, db)
            return book


    def restore(self, book_id, rev_id, expected):
        with self.store.tx() as db:
            book = self.store.get("books", book_id, db)
            self.store.check(book, expected)
            if self.store.active(db, book_id):
                raise Conflict("请先结束当前任务")
            old = self.store.get("revisions", rev_id, db)
            if old["book_id"] != book_id:
                raise Conflict("版本不属于当前作品")
            if old.get("legacy_chapter"):
                book['memory_dirty']=True
                current=self.store.get("revisions",book["candidate"] or book["accepted"],db)
                number=old["legacy_chapter"]
                if number>len(current["chapters"]):
                    raise Conflict("当前稿件不包含此历史章节")
                chapters=list(current["chapters"])
                chapters[number-1]=old["chapters"][number-1]
                return self.store.revision(db,book,chapters,[f for f in current["facts"] if f.get("chapter")!=number],"restore_chapter",current["complete"])
            book["title"]=old.get("title",book["title"])
            book['memory_dirty']=True
            if book.get("plan"):
                book["plan"]={**book["plan"],"title":book["title"],"lead":old.get("lead",book["plan"].get("lead",""))}
            # Early writer snapshots may contain every finished chapter before
            # the task's final complete flag is set. Completeness is structural;
            # it never grants manuscript acceptance.
            chapters=old['chapters']
            complete=[c.get('number') for c in chapters]==list(range(1,book['brief']['chapter_count']+1)) and all(
                c.get('complete') is True and isinstance(c.get('text'),str) and c['text'].strip() for c in chapters)
            return self.store.revision(db, book, chapters, old["facts"], "restore", complete)


    def merge(self,book_id,expected,groups):
        with self.store.tx() as db:
            book=self.store.get("books",book_id,db)
            self.store.check(book,expected)
            active=self.store.active(db,book_id)
            if not editable(active):
                raise Conflict("请先暂停到安全边界，再合并章节")
            old=self.store.get("revisions",book["candidate"] or book["accepted"],db)
            count=len(old["chapters"])
            if not groups or any(not g for g in groups) or [n for g in groups for n in g]!=list(range(1,count+1)):
                raise Conflict("分组必须按顺序覆盖每个已有章节一次，不能遗漏或重复")
            plan=book.get("plan") or dict(chapters=[dict(number=i+1,goal="保留已有事件",target_chars=max(100,len(c["text"]))) for i,c in enumerate(old["chapters"])])
            chapters=[]; planned=[]; mapping={}
            for number,group in enumerate(groups,1):
                chapters.append(dict(number=number,text="\n\n".join(old["chapters"][n-1]["text"] for n in group),
                                     complete=all(old["chapters"][n-1].get("complete") for n in group)))
                planned.append(dict(number=number,goal="；".join(plan["chapters"][n-1]["goal"] for n in group),
                                    scenes=[plan["chapters"][n-1]["goal"] for n in group],
                                    target_chars=sum(plan["chapters"][n-1]["target_chars"] for n in group)))
                mapping.update({n:number for n in group})
            for previous in plan["chapters"][count:]:
                number=len(planned)+1
                mapping[previous["number"]]=number
                planned.append({**previous,"number":number})
            book["brief_history"].append(book["brief"])
            book["plan_history"].append(plan)
            book["brief"]={**book["brief"],"chapter_count":len(planned)}
            book["plan"]={**plan,"chapters":planned}
            book["memory_dirty"]=True
            book["issues"]=[]
            rev=self.store.revision(db,book,chapters,[],"author_merge",old["complete"] and len(chapters)==len(planned))
            for job in active:
                self.store.archive_writing(job,'作者合并章节后，未完成章节需要使用新计划')
                destination="write" if job["kind"] in {"write","continue","replan"} else "review"
                change(job,revision=rev["id"],stage="extract",extract_chapter=1,refresh_queue=list(range(1,len(chapters)+1)),
                           refresh_after=destination,status="paused",round=0,partial=None,issues=[],error=None,
                           unapplied_author_requests=[],repair_queue=[],
                           notice="章节已按指定分组合并，正文内容保留；继续时重新整理故事状态。")
                if job.get("chapter_scope"):
                    job["chapter_scope"]=sorted({mapping[n] for n in job["chapter_scope"]})
                job["instruction"]+="\n作者已合并章节，旧编号到新编号对应："+encode(mapping)
                self.store.put("jobs",job["id"],job,db)
            return rev


    def metadata(self,book_id,expected,title,lead):
        if not title.strip():
            raise ValueError("标题不能为空")
        with self.store.tx() as db:
            book=self.store.get("books",book_id,db)
            self.store.check(book,expected)
            active=self.store.active(db,book_id)
            if not editable(active):
                raise Conflict("请先暂停任务，再修改标题导语")
            if not book["plan"]:
                raise Conflict("请先生成大纲")
            book["title"]=title.strip()
            book["plan"]={**book["plan"],"title":title.strip(),"lead":lead.strip()}
            source=book["candidate"] or book["accepted"]
            if source:
                old=self.store.get("revisions",source,db)
                rev=self.store.revision(db,book,old["chapters"],old["facts"],"author_metadata",old["complete"])
                for job in active:
                    self.store.archive_writing(job,'作者修改标题或导语后，未完成章节需要使用新的版本依据')
                    job["revision"]=rev["id"]
                    self.store.put("jobs",job["id"],job,db)
            else:
                book["version"]+=1
                self.store.put("books",book_id,book,db)
            return book

