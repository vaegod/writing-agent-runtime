"""Preview-bound author edits committed as one immutable candidate."""
from copy import deepcopy
import difflib
import json

from .lifecycle import editable
from .offline_check import check_manuscript, RULE_HASH
from .primitives import Conflict, digest, encode
from .edit_impact import make_plan, prepare_facts, schedule, merge_pending, POLICY_HASH


class BatchEdits:
    def __init__(self, store):
        self.store = store

    def prepare(self, db, book_id, expected, source_revision, edits):
        book = self.store.get('books',book_id,db)
        self.store.check(book,expected)
        active = self.store.active(db,book_id)
        if not editable(active):
            raise Conflict('请先暂停任务，再预览或保存多章修改')
        if source_revision != (book['candidate'] or book['accepted']):
            raise Conflict('候选版本已变化，请重新打开修改与预览')
        revision = self.store.get('revisions',source_revision,db)
        if revision['book_id'] != book_id:
            raise Conflict('版本不属于当前作品')
        numbers = [e['number'] for e in edits]
        if len(numbers)!=len(set(numbers)) or not numbers:
            raise ValueError('每章只能提交一次，至少选择一章')
        if sum(len(e['text']) for e in edits)>200000:
            raise ValueError('一次修改最多20万字符')
        chapters = deepcopy(revision['chapters'])
        changes = []
        for edit in sorted(edits,key=lambda e:e['number']):
            n,text = edit['number'],edit['text'].strip()
            chapter = next((c for c in chapters if c['number']==n),None)
            if not chapter or not text:
                raise ValueError('章节不存在或正文为空')
            if chapter['text']==text:
                continue
            changes.append(dict(number=n,before_hash=digest(chapter['text']),after_hash=digest(text),
                before_chars=len(''.join(chapter['text'].split())),after_chars=len(''.join(text.split())),
                diff='\n'.join(difflib.unified_diff(chapter['text'].splitlines(),text.splitlines(),
                    fromfile=f'第{n}章 · 修改前',tofile=f'第{n}章 · 修改后',lineterm=''))))
            chapters[chapters.index(chapter)] = dict(number=n,text=text,complete=True)
        binding = dict(book_id=book_id,version=expected,source_revision=source_revision,
            source_hash=digest(revision['chapters']),rules=RULE_HASH,edit_policy=POLICY_HASH,
            edits=sorted(edits,key=lambda e:e['number']))
        token = digest(binding)
        candidate = dict(revision,chapters=chapters)
        report = check_manuscript(book,candidate)
        # This is a draft check, never a report about a persisted revision.
        report.update(draft=True,revision=None,source_revision=source_revision)
        impact=make_plan(book,revision,chapters)
        prepare_facts(revision,chapters,impact)
        scope=merge_pending(impact,book,revision,active)
        return book,active,revision,chapters,dict(preview_token=token,book_id=book_id,book_version=expected,
            source_revision=source_revision,changes=changes,changed_chapters=[r['number'] for r in changes],
            untouched_chapters=[c['number'] for c in chapters if c['number'] not in {r['number'] for r in changes}],
            after_check=report,impact=scope,model_calls=0,body_saved=False)

    def preview(self, book_id, expected, source_revision, edits):
        with self.store.read() as db:
            return self.prepare(db,book_id,expected,source_revision,edits)[-1]

    def save(self, book_id, expected, source_revision, edits, preview_token):
        request_hash = digest(dict(book_id=book_id,expected_version=expected,source_revision=source_revision,
                                   edits=sorted(edits,key=lambda e:e['number']),preview_token=preview_token))
        operation = 'author-batch:'+book_id+':'+preview_token
        with self.store.tx() as db:
            saved = db.execute('SELECT data FROM operations WHERE id=?',(operation,)).fetchone()
            if saved:
                record = json.loads(saved[0])
                if record['request_hash']!=request_hash:
                    raise Conflict('预览内容与保存请求不一致，请重新预览')
                return dict(record['result'],replayed=True)
            book,active,old,chapters,preview = self.prepare(db,book_id,expected,source_revision,edits)
            if preview['preview_token'] != preview_token:
                raise Conflict('预览后内容或检查规则发生变化，请重新预览')
            changed = preview['changed_chapters']
            if not changed:
                raise ValueError('没有实际正文修改，无需保存新版本')
            book_before=deepcopy(book)
            impact=make_plan(book,old,chapters)
            facts=prepare_facts(old,chapters,impact)
            new = self.store.revision(db,book,chapters,facts,'author_batch_edit',old['complete'])
            scope=schedule(self.store,db,book_before,old,book,new,impact,active)
            for job in active:
                self.store.event(db,job['id'],'author_batch_edit',chapters=changed,revision=new['id'],body_scope_verified=True)
            self.store.put('books',book_id,book,db)
            result=dict(revision=new['id'],book_version=book['version'],changed_chapters=changed,
                untouched_chapters=preview['untouched_chapters'],model_calls=0,jobs_paused=True,replayed=False,
                check=check_manuscript(book,new),impact=scope)
            db.execute('INSERT INTO operations VALUES(?,?)',(operation,encode(dict(request_hash=request_hash,result=result))))
            return result
