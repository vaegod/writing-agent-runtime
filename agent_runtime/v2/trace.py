"""Append-only tracing and read-only waterfall projections for V2 tasks."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter, time

from .lifecycle import TERMINAL
from .primitives import uid


QUIESCENT = TERMINAL | {"waiting_author", "paused", "recoverable_error", "cleanup_error"}
_active_span = ContextVar("v2_active_trace_span", default=None)


def current_span_id():
    return _active_span.get()


@contextmanager
def trace_span(store, job_id, stage, actor, kind, **payload):
    """Persist both endpoints using short, separate transactions."""
    span_id = uid()
    parent_id = _active_span.get()
    started_at, start = time(), perf_counter()
    store.trace_event(job_id, stage, actor, kind + "_started", started_at=started_at,
                      span_id=span_id, parent_span_id=parent_id, payload=payload)
    token = _active_span.set(span_id)
    outcome = {"outcome": "ok"}
    try:
        yield outcome
    except BaseException as exc:
        if outcome["outcome"] == "ok":
            outcome.update(outcome="error", error_type=type(exc).__name__)
        raise
    finally:
        _active_span.reset(token)
        elapsed = perf_counter() - start
        store.trace_event(job_id, stage, actor, kind + "_finished", started_at=started_at,
                          ended_at=started_at + elapsed, duration_ms=round(elapsed * 1000, 3),
                          span_id=span_id, parent_span_id=parent_id, payload=outcome)


def budget_snapshot(budget):
    return {key: budget[key] for key in ("calls", "tokens", "cost", "base_calls", "base_tokens",
                                         "hard_calls", "hard_tokens", "hard_cost", "cost_known")
            if key in budget}


def trace_job_change(store, db, job_id, before, job):
    stage, status = job["stage"], job["status"]
    previous_stage, previous_status, previous_control, previous_budget = before
    if previous_stage != stage:
        store.trace_event(job_id, stage, "worker", "stage_changed", db=db,
                          payload={"from_stage": previous_stage, "to_stage": stage})
    if previous_status != status:
        if status in TERMINAL:
            kind = "job_finished"
        elif status == "waiting_author":
            kind = "waiting_for_confirmation"
        elif status in QUIESCENT:
            kind = "job_interrupted"
        else:
            kind = "job_status"
        store.trace_event(job_id, stage, "worker", kind, db=db,
                          payload={"previous_status": previous_status, "status": status})
    if previous_control != job.get("control") and job.get("control"):
        store.trace_event(job_id, stage, "author", "control_requested", db=db,
                          payload={"action": job["control"]})
    old = budget_snapshot(previous_budget)
    new = budget_snapshot(job.get("budget") or {})
    if old != new:
        delta = {key: new.get(key, 0) - old.get(key, 0) for key in ("calls", "tokens", "cost")}
        store.trace_event(job_id, stage, "budget", "budget_changed", db=db,
                          payload={"current": new, "delta": delta, "currency": "CNY"})


def build_spans(events):
    spans = {}
    for event in events:
        span_id = event["span_id"]
        if not span_id:
            continue
        row = spans.setdefault(span_id, {
            "span_id": span_id, "parent_span_id": event["parent_span_id"], "job_id": event["job_id"],
            "stage": event["stage"], "actor": event["actor"], "kind": event["event_type"].rsplit("_", 1)[0],
            "started_at": event["started_at"], "ended_at": None, "duration_ms": None,
            "outcome": "running", "payload": {},
        })
        row["payload"].update(event["payload"])
        if event["ended_at"] is not None:
            row.update(ended_at=event["ended_at"], duration_ms=event["duration_ms"],
                       outcome=event["payload"].get("outcome", "ok"))
    return sorted(spans.values(), key=lambda row: (row["started_at"], row["span_id"]))


def parallel_summary(spans):
    changes = defaultdict(int)
    critics = [row for row in spans if row["kind"] == "critic" and row["ended_at"] is not None]
    for row in critics:
        changes[row["started_at"]] += 1
        changes[row["ended_at"]] -= 1
    active = maximum = 0
    previous = occupied = overlapping = 0.0
    for at, change in sorted(changes.items()):
        if active:
            occupied += at - previous
        if active >= 2:
            overlapping += at - previous
        active += change
        maximum = max(maximum, active)
        previous = at
    return dict(critic_spans=len(critics), max_concurrency=maximum,
                sum_duration_ms=round(sum(row["duration_ms"] for row in critics), 3),
                occupied_ms=round(occupied * 1000, 3), overlap_ms=round(overlapping * 1000, 3))
