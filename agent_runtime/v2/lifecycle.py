"""Single task vocabulary and policies shared by API, stages and persistence."""
from enum import Enum
from typing import TypedDict

from .primitives import Conflict


class Stage(str, Enum):
    PLAN = "plan"
    APPROVE = "approve"
    WRITE = "write"
    EXTRACT = "extract"
    REVIEW = "review"
    REPAIR = "repair"
    FINISH = "finish"


class Status(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_AUTHOR = "waiting_author"
    PAUSED = "paused"
    ERROR = "recoverable_error"
    READY = "candidate_ready"
    INCOMPLETE = "revision_incomplete"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    CLEANUP = "cleanup_pending"
    CLEANUP_ERROR = "cleanup_error"


TERMINAL = frozenset({"candidate_ready", "revision_incomplete", "completed", "cancelled"})
BUSY = frozenset({"queued", "running", "cleanup_pending", "cleanup_error"})
ACTIVE = frozenset(s.value for s in Status)-TERMINAL
RUNNABLE = frozenset({"queued", "running", "waiting_author", "cleanup_pending"})
RESUMABLE = frozenset({"paused", "recoverable_error"})


class State(TypedDict, total=False):
    job_id: str
    book_id: str
    stage: str
    revision: str | None
    chapter: int | None
    round: int
    scene: str | None


def validate(job):
    try:
        Stage(job["stage"])
        Status(job["status"])
    except (ValueError, KeyError) as exc:
        raise Conflict("任务阶段或状态不合法，未提交变更") from exc
    if type(job.get("round", 0)) is not int or job.get("round", 0) < 0:
        raise Conflict("修订轮数不合法")


def change(job, **changes):
    candidate = {**job, **changes}
    validate(candidate)
    job.update(changes)
    return job


def editable(jobs):
    return not any(j["status"] in BUSY for j in jobs)


def can_export(jobs):
    return editable(jobs)


def can_model(job):
    return job["status"] in {"queued","running"} and job.get("control") not in {"pause","cancel"}


NEXT = {
    "plan": {"plan","approve"}, "approve":{"approve","write"},
    "write":{"write","extract","review"}, "extract":{"extract","write","repair","review","plan","approve","finish"},
    "review":{"review","repair","finish"}, "repair":{"repair","extract","review"}, "finish":{"finish"},
}


def validate_progress(before, job):
    validate(job)
    stopped = job.get('automatic_stop') or {}
    if (before == 'repair' and job['stage'] == 'finish' and job['status'] == 'revision_incomplete'
            and stopped.get('revision') == job.get('revision')
            and stopped.get('code') in {'no_verified_progress','unchanged_review_basis'}):
        return
    if job["stage"] not in NEXT.get(before,set()):
        raise Conflict("执行节点返回了不允许的阶段变化，事务已回滚")
