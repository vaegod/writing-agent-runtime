from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from copy import deepcopy
from threading import Lock


from .primitives import uid, encode, digest, Conflict
from .revision_repository import RevisionRepository
from .book_service import BookService
from .lifecycle import ACTIVE, BUSY, RESUMABLE, TERMINAL, RUNNABLE, validate, validate_progress, change


class Store:
    def __init__(self, root: Path):
        self._write_lock = Lock()
        self.root = root.resolve()
        self.folder = self.root / ".agent_v2"
        self.folder.mkdir(exist_ok=True)
        self.path = self.folder / "data.sqlite3"
        self.revisions = RevisionRepository()
        self.books = BookService(self)
        with self.tx() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS books(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS revisions(id TEXT PRIMARY KEY, book_id TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, book_id TEXT NOT NULL, idem TEXT NOT NULL UNIQUE, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS calls(id TEXT PRIMARY KEY, job_id TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_job ON events(job_id,id);
            CREATE INDEX IF NOT EXISTS revisions_book ON revisions(book_id);
            CREATE INDEX IF NOT EXISTS jobs_book ON jobs(book_id);
            CREATE INDEX IF NOT EXISTS calls_job ON calls(job_id);
            CREATE TABLE IF NOT EXISTS chapter_versions(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS continuity_sources(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS content_versions(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memory_versions(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS job_index(id TEXT PRIMARY KEY,book_id TEXT NOT NULL,status TEXT NOT NULL,
                stage TEXT NOT NULL,updated REAL NOT NULL,created REAL NOT NULL,last_served REAL NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS runnable_jobs ON job_index(status,last_served,created);
            CREATE TABLE IF NOT EXISTS story_graphs(id TEXT PRIMARY KEY,book_id TEXT NOT NULL,revision_id TEXT NOT NULL,data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS story_entities(graph_id TEXT NOT NULL,id TEXT NOT NULL,name TEXT NOT NULL,data TEXT NOT NULL,PRIMARY KEY(graph_id,id));
            CREATE TABLE IF NOT EXISTS story_relations(graph_id TEXT NOT NULL,id INTEGER NOT NULL,source TEXT NOT NULL,predicate TEXT NOT NULL,target TEXT NOT NULL,data TEXT NOT NULL,PRIMARY KEY(graph_id,id));
            CREATE INDEX IF NOT EXISTS graph_entity_names ON story_entities(graph_id,name);
            CREATE INDEX IF NOT EXISTS graph_relationship_source ON story_relations(graph_id,source,predicate);
            CREATE INDEX IF NOT EXISTS graph_relationship_target ON story_relations(graph_id,target);
            CREATE INDEX IF NOT EXISTS graphs_book ON story_graphs(book_id);
            ''')
            for key, raw in db.execute("SELECT id,data FROM jobs WHERE id NOT IN (SELECT id FROM job_index)").fetchall():
                job=json.loads(raw)
                self.index_job(db,job)

    @contextmanager
    def read(self):
        # Polling must not acquire BEGIN IMMEDIATE's global write lock.
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA query_only=ON")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def tx(self):
        # Serialize writers sharing this store, including concurrent critics.
        # SQLite still arbitrates writers from other stores and processes.
        with self._write_lock:
            db = sqlite3.connect(self.path, timeout=30)
            try:
                db.execute("PRAGMA busy_timeout=30000")
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()

    def get(self, table, key, db=None):
        if db is None:
            with self.read() as conn:
                return self.get(table, key, conn)
        row = db.execute(f"SELECT data FROM {table} WHERE id=?", (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        record = json.loads(row[0])
        return self.revisions.hydrate(db,record) if table=="revisions" else record

    def put(self, table, key, data, db):
        if table=="jobs":
            validate(data)
            self.index_job(db,data)
        if table=="revisions":
            data=self.revisions.pack(db,data)
        db.execute(f"UPDATE {table} SET data=? WHERE id=?", (encode(data), key))

    def all(self, table):
        with self.read() as db:
            records=[json.loads(r[0]) for r in db.execute(f"SELECT data FROM {table} ORDER BY rowid DESC")]
            return [self.revisions.hydrate(db,r) for r in records] if table=="revisions" else records

    def versions_for(self, book_id):
        """History headings need metadata, not all books' chapter bodies and indexes."""
        with self.read() as db:
            records=[json.loads(r[0]) for r in db.execute('SELECT data FROM revisions WHERE book_id=? ORDER BY rowid DESC',(book_id,))]
        return [{k:v for k,v in r.items() if k not in {'chapters','facts','continuity_sources'}} for r in records]

    def index_job(self, db, job):
        db.execute("""INSERT INTO job_index(id,book_id,status,stage,updated,created,last_served)
            VALUES(?,?,?,?,?,?,0) ON CONFLICT(id) DO UPDATE SET status=excluded.status,
            stage=excluded.stage,updated=excluded.updated""",
            (job["id"],job["book_id"],job["status"],job["stage"],job.get("updated",0),job.get("created",0)))

    def jobs_for(self, book_id):
        with self.read() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT data FROM jobs WHERE book_id=? ORDER BY rowid DESC",(book_id,))]

    def usage_summary(self, job_id):
        from .efficiency import cost_breakdown
        with self.read() as db:
            job = self.get('jobs', job_id, db)
            rows = db.execute("""SELECT json_extract(data,'$.status'),json_extract(data,'$.role'),
                json_extract(data,'$.response.usage'),json_extract(data,'$.reserved_cost')
                FROM calls WHERE job_id=?""", (job_id,))
            calls = [dict(status=r[0],role=r[1],usage=json.loads(r[2]) if r[2] else {},reserved_cost=r[3]) for r in rows]
        return cost_breakdown(calls, job.get('snapshot', {}).get('profiles', {}))

    def scheduled_jobs(self):
        with self.read() as db:
            placeholders=",".join("?" for _ in RUNNABLE)
            return [json.loads(r[0]) for r in db.execute(
                f"SELECT j.data FROM jobs j JOIN job_index i ON j.id=i.id WHERE i.status IN ({placeholders}) ORDER BY i.last_served,i.created,i.id",
                tuple(RUNNABLE))]

    def setting(self, key, default=None):
        try:
            return self.get("settings", key)
        except KeyError:
            return default

    def save_setting(self, key, value):
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, encode(value)))

    def event(self, db, job_id, kind, **data):
        db.execute("INSERT INTO events(job_id,data) VALUES(?,?)", (job_id, encode(dict(kind=kind, time=time.time(), **data))))

    def events(self, job_id, after=0):
        with self.read() as db:
            return [dict(id=r[0], **json.loads(r[1])) for r in db.execute(
                "SELECT id,data FROM events WHERE job_id=? AND id>? ORDER BY id LIMIT 300", (job_id, after))]


    def check(self, book, expected):
        if book["version"] != expected:
            raise Conflict("作品已变化，请刷新后再操作")

    def active(self, db, book_id):
        rows = db.execute("SELECT data FROM jobs WHERE book_id=?", (book_id,))
        return [j for r in rows if (j := json.loads(r[0]))["status"] in ACTIVE]



    def purge_checkpoints(self, job_ids):
        """Remove LangGraph checkpoints belonging to purged story jobs."""
        ids = sorted(set(job_ids or []))
        path = self.folder / "checkpoints.sqlite3"
        if not ids or not path.exists():
            return
        placeholders = ",".join("?" for _ in ids)
        with sqlite3.connect(path, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("writes", "checkpoints"):
                if table in tables:
                    db.execute(f"DELETE FROM {table} WHERE thread_id IN ({placeholders})", ids)
            db.commit()

    def update_job(self, job_id, **changes):
        with self.tx() as db:
            job = self.get("jobs", job_id, db)
            job.update(changes, updated=time.time())
            self.put("jobs", job_id, job, db)
            self.event(db, job_id, "status", status=job["status"], stage=job["stage"], error=job.get("error"))
            return job

    def claim(self, job_id):
        with self.tx() as db:
            job=self.get("jobs",job_id,db)
            if job["status"] not in {"queued","running"}:
                return None
            if job.get("control"):
                job.update(status="cancelled" if job["control"]=="cancel" else "paused",control=None)
                self.put("jobs",job_id,job,db)
                return None
            job.update(status="running",updated=time.time(),error=None)
            self.put("jobs",job_id,job,db)
            db.execute("UPDATE job_index SET last_served=? WHERE id=?",(time.time(),job_id))
            return job


    def revision(self, db, book, chapters, facts=None, source=None, complete=False):
        from .story import impact
        parent=book["candidate"] or book["accepted"]
        previous=self.get("revisions",parent,db) if parent else None
        rev = dict(id=uid(), book_id=book["id"], parent=book["candidate"] or book["accepted"],
                   chapters=chapters, facts=facts or [], source=source, complete=complete,
                   impacts=impact(previous,chapters),
                   title=book["title"],lead=(book.get("plan") or {}).get("lead",""),
                   hash=digest(chapters), created=time.time())
        if previous and source in {'author_edit','author_batch_edit'}:
            from .edit_impact import formatting_only
            if formatting_only(previous['chapters'],chapters):
                rev['impacts']=deepcopy(previous.get('impacts',[]))
        stored=self.revisions.pack(db,rev)
        rev.update(content_version=stored["content_version"],memory_version=stored["memory_version"],storage_version=2)
        db.execute("INSERT INTO revisions VALUES(?,?,?)", (rev["id"], book["id"], encode(stored)))
        book["candidate"] = rev["id"]
        book["version"] += 1
        self.put("books", book["id"], book, db)
        return rev

    def node_commit(self, job_id, op, callback):
        with self.tx() as db:
            row = db.execute("SELECT data FROM operations WHERE id=?", (op,)).fetchone()
            if row:
                return json.loads(row[0])
            job = self.get("jobs", job_id, db)
            book = self.get("books", job["book_id"], db)
            if job.get("rewrite_cleanup") and job["rewrite_cleanup"]["state"] != "done":
                raise Conflict("重写清理尚未完成，不能提交正文或推进流程")
            if job.get('control')=='cancel' or job['status']=='cancelled':
                job.update(status='cancelled',control=None,updated=time.time())
                self.put('jobs',job_id,job,db)
                result={'cancelled':True,'response_retained':True}
                db.execute('INSERT INTO operations VALUES(?,?)',(op,encode(result)))
                self.event(db,job_id,'late_response_retained',operation=op)
                return result
            before_stage=job["stage"]
            result = callback(db, job, book)
            validate_progress(before_stage,job)
            job["updated"] = time.time()
            self.put("jobs", job_id, job, db)
            self.put("books", book["id"], book, db)
            db.execute("INSERT INTO operations VALUES(?,?)", (op, encode(result)))
            self.event(db, job_id, "node_completed", operation=op, stage=job["stage"])
            return result

    def operation(self, op):
        try:
            return self.get("operations", op)
        except KeyError:
            return None







    def projection(self, book_id):
        from .story import memory, valid_fact
        from .story_graph import StoryGraphRepository
        book = self.get("books", book_id)
        if book.get("legacy"):
            book["legacy"]={k:v for k,v in book["legacy"].items() if k!="state"}
        jobs = self.jobs_for(book_id)
        for job in jobs:
            job.pop("snapshot", None)
            job.pop('review_reuse', None)
            job.pop('repair_progress', None)
            if job['status'] in {'candidate_ready','revision_incomplete'}:
                from .repair_policy import revision_outcome
                job['revision_result'] = revision_outcome(job)
        current=self.get("revisions",book["candidate"] or book["accepted"]) if book["candidate"] or book["accepted"] else None
        from .editorial import acceptance_state, plan_problems
        acceptance = acceptance_state(book, current) if current else dict(state='pending', reason='尚无正文')
        planning_problems = plan_problems(book.get('plan'), book['brief'])
        hashes={}
        if book.get("quality_report"):
            report=book["quality_report"]
            reviewed_memory=report.get('memory_hash')
            if reviewed_memory is None and report.get('revision'):
                try: reviewed_memory=digest(self.get('revisions',report['revision'])['facts'])
                except KeyError: pass
            report["stale"] = not current or report.get("content_hash") != current["hash"] or report.get("requirements_hash") != digest(book["brief"]) or report.get("plan_hash") != digest(book["plan"]) or reviewed_memory != digest(current['facts'])
        for issue in book["issues"]:
            source=issue.get("revision")
            if source not in hashes:
                try:hashes[source]=self.get("revisions",source)["hash"]
                except KeyError:hashes[source]=None
            issue["stale"]=not current or hashes[source]!=current["hash"] or (
                issue.get("requirements_hash") is not None and issue["requirements_hash"]!=digest(book["brief"])) or (
                issue.get("plan_hash") is not None and issue["plan_hash"]!=digest(book["plan"]))
        if current:
            for fact in current['facts']:
                fact['stale']=not valid_fact(fact,current['chapters']) and fact.get('status')!='rejected'
        graph=StoryGraphRepository(self).query(current,book.get("plan") or {},book["brief"]) if current else {}
        return dict(book=book, candidate=current if book['candidate'] else None,story_graph=graph, acceptance=acceptance,
                    plan_check=dict(state='needs_review' if planning_problems else 'ready', problems=planning_problems),
                    story_state=memory(current,book.get('plan') or {}) if current else {},
                    accepted=self.get("revisions", book["accepted"]) if book["accepted"] else None,
                    jobs=jobs, versions=self.versions_for(book_id))

    def adopt(self, *args, **kwargs):
        return self.books.adopt(*args, **kwargs)

    def archive_writing(self, *args, **kwargs):
        return self.books.archive_writing(*args, **kwargs)

    def control(self, *args, **kwargs):
        return self.books.control(*args, **kwargs)

    def create_book(self, *args, **kwargs):
        return self.books.create_book(*args, **kwargs)

    def create_job(self, *args, **kwargs):
        return self.books.create_job(*args, **kwargs)

    def edit(self, *args, **kwargs):
        return self.books.edit(*args, **kwargs)

    def merge(self, *args, **kwargs):
        return self.books.merge(*args, **kwargs)

    def metadata(self, *args, **kwargs):
        return self.books.metadata(*args, **kwargs)

    def reset_for_rewrite(self, *args, **kwargs):
        return self.books.reset_for_rewrite(*args, **kwargs)

    def restore(self, *args, **kwargs):
        return self.books.restore(*args, **kwargs)
