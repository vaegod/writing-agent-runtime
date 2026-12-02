from __future__ import annotations

import os
import sqlite3
import threading
import time

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from ..config import load_settings
from .store import Store, Conflict
from .gateway import Gateway
from .engine import Engine
from .maintenance import complete_rewrite
from .lifecycle import RUNNABLE, TERMINAL


def tick(store, engine):
    for job in store.scheduled_jobs():
        if job["status"] not in RUNNABLE:
            continue
        config={"configurable":{"thread_id":job["id"]}}
        try:
            if job["status"] == "cleanup_pending":
                complete_rewrite(store, engine.gateway.settings, job["id"])
                return True
            if job["status"]=="waiting_author":
                if job["stage"]!="approve":
                    continue
                checkpoint=engine.graph.get_state(config)
                if checkpoint.next == ("approve",):
                    continue
                engine.graph.invoke({"job_id":job["id"]},config)
                return True
            if job.get("control"):
                store.update_job(job["id"],status="cancelled" if job["control"]=="cancel" else "paused",control=None)
                return True
            job=store.claim(job["id"])
            if job is None:
                continue
            state=engine.graph.get_state(config)
            if state.next == ("approve",) and job["stage"] != "approve":
                engine.graph.invoke(Command(resume=True),config)
            else:
                engine.graph.invoke({"job_id":job["id"]},config)
            current=store.get("jobs",job["id"])
            if current.get("control"):
                store.update_job(job["id"],status="cancelled" if current["control"]=="cancel" else "paused",control=None)
        except Exception as exc:
            current=store.get("jobs",job["id"])
            if current["status"] == "cleanup_error":
                return True
            if current["status"] in TERMINAL:
                # A checkpoint failure cannot undo an already committed result.
                with store.tx() as db:
                    store.event(db,job["id"],"checkpoint_notice",reason=type(exc).__name__)
                return True
            control=current.get("control")
            status="cancelled" if control=="cancel" else "paused" if control=="pause" else "recoverable_error"
            # Provider exceptions are sanitized by Gateway; do not expose secrets in generic errors.
            message=str(exc) if isinstance(exc,(Conflict,ValueError)) else f"执行异常：{type(exc).__name__}，已保存进度"
            store.update_job(job["id"],status=status,error=message,control=None)
        return True
    return False


def cycle(store, engine, stop, health):
    """Transient storage faults degrade health and back off, not exit."""
    try:
        if store.setting("shutdown", False):
            return False
        worked = tick(store, engine)
        health.pop("error", None)
        if not worked:
            stop.wait(.5)
    except Exception as exc:
        # Health contains a class name only, never provider or database secrets.
        health["error"] = f"后台暂时无法推进：{type(exc).__name__}；正在等待重试"
        stop.wait(2)
    return True


def main():
    settings=load_settings()
    store=Store(settings.workspace_root)
    lock=open(store.folder/"worker.lock","a+b")
    lock.seek(0)
    lock.write(b"0")
    lock.flush()
    lock.seek(0)
    try:
        if os.name=="nt":
            import msvcrt
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        return
    stop=threading.Event()
    worker_health={}
    store.save_setting("shutdown",False)
    def heartbeat():
        while not stop.wait(2):
            try:
                store.save_setting("worker",dict(pid=os.getpid(),heartbeat=time.time(),**worker_health))
            except (sqlite3.Error, OSError):
                worker_health["error"]="后台数据库暂时不可用；正在等待重试"
    thread=threading.Thread(target=heartbeat,daemon=True)
    thread.start()
    try:
        with SqliteSaver.from_conn_string(str(store.folder/"checkpoints.sqlite3")) as saver:
            engine=Engine(store,Gateway(store,settings),saver)
            while cycle(store,engine,stop,worker_health):
                pass
    finally:
        stop.set()
        try:
            store.save_setting("worker",dict(pid=os.getpid(),heartbeat=0))
        finally:
            lock.close()


if __name__=="__main__":
    main()
