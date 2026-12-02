"""Resumable, scoped cleanup for an explicitly requested story rewrite."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from ..locking import file_lock, RunBusyError
from .store import Conflict, digest


def inside_file(path, root):
    path, root = Path(path).resolve(), Path(root).resolve()
    return path != root and path.is_relative_to(root)


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def cleanup_manifest(store, db, book):
    story_root = store.root / "短篇"
    entries = {}
    registrations = []

    def add(path, expected=None, registered=False):
        path = Path(path)
        if not inside_file(path, story_root) or not path.is_file() or path.is_symlink():
            return
        preserve = registered and (not expected or digest(path.read_text(encoding="utf-8")) != expected)
        entries[str(path.resolve())] = dict(path=str(path.resolve()), hash=file_hash(path),
                                           preserve=preserve)

    for key, raw in db.execute("SELECT id,data FROM settings"):
        if key == f"export:{book['id']}" or key.startswith(f"force-export:{book['id']}:"):
            record = json.loads(raw)
            registrations.append(dict(key=key, record=record))
            if record.get("path"):
                add(record["path"], record.get("hash"), registered=True)

    # Only known legacy outputs are eligible. Author notes and arbitrary
    # directories in a story folder are not generated artifacts.
    legacy = book.get("legacy") or {}
    if legacy.get("source"):
        folder = Path(legacy["source"])
        for name in ("正文.md", "投稿包.md", "审稿意见.md", "自检.md", "分类说明.md"):
            path = folder / name
            if name == "正文.md" and legacy.get("body_hash"):
                if path.is_file() and inside_file(path, story_root):
                    unchanged = digest(path.read_text(encoding="utf-8-sig")) == legacy["body_hash"]
                    add(path)
                    if str(path.resolve()) in entries:
                        entries[str(path.resolve())]["preserve"] = not unchanged
            else:
                # Without a trusted export hash, retain the legacy file.
                add(path, registered=True)
    # Legacy exports not carrying a registration are also retained, not
    # recursively removed together with unrelated author files.
    add(story_root / f"v2_{book['id']}" / "投稿包.md", registered=True)
    return dict(state="pending", artifacts=list(entries.values()), registrations=registrations,
                preserved=[], old_job_ids=[])


def complete_rewrite(store, settings, job_id):
    """A replay finishes cleanup before making the new task runnable."""
    try:
        with file_lock(store.folder / "rewrite-cleanup.lock"):
            job = store.get("jobs", job_id)
            cleanup = job.get("rewrite_cleanup")
            if not cleanup or cleanup.get("state") == "done":
                return job
            preserved = []
            try:
                store.purge_checkpoints(cleanup["old_job_ids"])
                for entry in cleanup["artifacts"]:
                    path = Path(entry["path"])
                    if not inside_file(path, settings.story_root):
                        preserved.append(str(path))
                        continue
                    if not path.exists():
                        continue
                    if path.is_symlink() or not path.is_file() or entry["preserve"] or file_hash(path) != entry["hash"]:
                        preserved.append(str(path))
                        continue
                    # Recheck the resolved target at the actual deletion boundary.
                    if not inside_file(path, settings.story_root):
                        raise Conflict("重写清理路径已变化，已停止清理")
                    path.unlink()
                with store.tx() as db:
                    current = store.get("jobs", job_id, db)
                    for registration in cleanup["registrations"]:
                        row = db.execute("SELECT data FROM settings WHERE id=?", (registration["key"],)).fetchone()
                        if row and json.loads(row[0]) == registration["record"]:
                            db.execute("DELETE FROM settings WHERE id=?", (registration["key"],))
                    current["rewrite_cleanup"].update(state="done", preserved=preserved)
                    current.update(status="queued", error=None)
                    if preserved:
                        current.setdefault("warnings", []).append("重写保留了外部修改或无法确认来源的文件；原位置与路径记录可在运行记录查看。")
                    store.put("jobs", job_id, current, db)
                    store.event(db, job_id, "rewrite_cleanup_completed", preserved=preserved)
                return store.get("jobs", job_id)
            except (OSError, sqlite3.Error, Conflict) as exc:
                store.update_job(job_id, status="cleanup_error",
                                 error=f"重写清理未完成：{type(exc).__name__}；新任务未启动，请重试清理")
                raise Conflict("重写清理未完成，新任务未启动；可以用同一请求或继续按钮重试清理") from exc
    except RunBusyError as exc:
        raise Conflict("重写清理正在执行，请稍后重试同一请求") from exc
