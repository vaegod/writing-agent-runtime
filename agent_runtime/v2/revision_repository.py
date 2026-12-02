"""Immutable, deduplicated content and memory behind the legacy revision API."""
from .primitives import digest, encode


class RevisionRepository:
    def index_sources(self, db, revision):
        """Backfill only derived source references; preserve the immutable manuscript."""
        from .continuity import chapter_sources
        for chapter in revision['chapters']:
            db.execute('INSERT OR IGNORE INTO continuity_sources VALUES(?,?)',
                       (digest(chapter), encode(chapter_sources(chapter))))
        return len(revision['chapters'])

    def pack(self, db, revision):
        if "chapters" not in revision or "facts" not in revision:
            return dict(revision)
        chapters = revision["chapters"]
        facts = revision["facts"]
        chapter_ids = []
        for chapter in chapters:
            key = digest(chapter)
            db.execute("INSERT OR IGNORE INTO chapter_versions VALUES(?,?)", (key, encode(chapter)))
            from .continuity import chapter_sources
            db.execute('INSERT OR IGNORE INTO continuity_sources VALUES(?,?)', (key, encode(chapter_sources(chapter))))
            chapter_ids.append(key)
        content = digest(chapter_ids)
        memory = digest(facts)
        db.execute("INSERT OR IGNORE INTO content_versions VALUES(?,?)", (content, encode(chapter_ids)))
        db.execute("INSERT OR IGNORE INTO memory_versions VALUES(?,?)", (memory, encode(facts)))
        record = {k:v for k,v in revision.items() if k not in {"chapters","facts","continuity_sources"}}
        record.update(storage_version=2, content_version=content, memory_version=memory)
        return record

    def hydrate(self, db, record):
        import json
        if record.get("storage_version") != 2:
            return record
        def read(table, key):
            row = db.execute(f"SELECT data FROM {table} WHERE id=?", (key,)).fetchone()
            if row is None:
                raise ValueError("正文或记忆版本缺失，不能恢复稿件")
            return json.loads(row[0])
        chapter_ids = read("content_versions", record["content_version"])
        chapters = [read('chapter_versions', key) for key in chapter_ids]
        sources = []
        from .continuity import chapter_sources
        for key, chapter in zip(chapter_ids, chapters):
            row = db.execute('SELECT data FROM continuity_sources WHERE id=?', (key,)).fetchone()
            sources.extend(json.loads(row[0]) if row else chapter_sources(chapter))
        return {**record, 'chapters': chapters, 'continuity_sources': sources,
                "facts":read("memory_versions", record["memory_version"])}

    def collect(self, db):
        import json
        records = [json.loads(r[0]) for r in db.execute("SELECT data FROM revisions")]
        content_ids = {r["content_version"] for r in records if r.get("storage_version")==2}
        memory_ids = {r["memory_version"] for r in records if r.get("storage_version")==2}
        for table, live in (("content_versions",content_ids),("memory_versions",memory_ids)):
            dead = [(r[0],) for r in db.execute(f"SELECT id FROM {table}") if r[0] not in live]
            db.executemany(f"DELETE FROM {table} WHERE id=?",dead)
        chapters = {key for r in db.execute("SELECT data FROM content_versions") for key in json.loads(r[0])}
        db.executemany("DELETE FROM chapter_versions WHERE id=?",
                       [(r[0],) for r in db.execute("SELECT id FROM chapter_versions") if r[0] not in chapters])
        db.executemany('DELETE FROM continuity_sources WHERE id=?',
                       [(r[0],) for r in db.execute('SELECT id FROM continuity_sources') if r[0] not in chapters])
