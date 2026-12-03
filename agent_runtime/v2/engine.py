from __future__ import annotations
from langgraph.errors import GraphInterrupt
from langgraph.graph import StateGraph, START, END
from .lifecycle import State, Stage
from .runtime_helpers import paragraphs, join_fragment, collapse_loops, strip_prefix_replay, tail_after_anchor, bounded_paragraphs, generation_loop, normalize_plan
from .stages.planning import PlanningStage
from .stages.writing import WritingStage
from .stages.extraction import ExtractionStage
from .stages.review import ReviewStage
from .stages.revision import RevisionStage
from .context import ContextBuilder
from .trace import trace_span


class Engine(PlanningStage, WritingStage, ExtractionStage, ReviewStage, RevisionStage):
    def __init__(self, store, gateway, saver):
        self.store, self.gateway = store, gateway
        self.context_builder=ContextBuilder(getattr(gateway, 'chapter_retriever', None))
        graph = StateGraph(State)
        for name in (stage.value for stage in Stage):
            graph.add_node(name, self.checkpoint_node(name))
            graph.add_edge(name, END)
        graph.add_conditional_edges(START, lambda s:self.store.get("jobs",s["job_id"])["stage"])
        self.graph = graph.compile(checkpointer=saver)


    def checkpoint_node(self,name):
        method=getattr(self,name)
        def execute(state):
            job_id = state["job_id"]
            with trace_span(self.store, job_id, name, "worker", "stage", node=name) as span:
                try:
                    method(state)
                except GraphInterrupt:
                    span["outcome"] = "waiting_author"
                    self.store.trace_event(job_id, name, "worker", "interrupt_waiting",
                                           payload={"status": "waiting_author", "node": name})
                    raise
            job=self.store.get("jobs",state["job_id"])
            revision=self.store.get("revisions",job["revision"]) if job["revision"] else {"chapters":[]}
            cursor=(job.get("repair_queue") or [None])[0] if job["stage"]=="repair" else job.get("extract_chapter") if job["stage"]=="extract" else len(revision["chapters"])+1 if job["stage"]=="write" else None
            return dict(job_id=job["id"],book_id=job["book_id"],stage=job["stage"],revision=job["revision"],chapter=cursor,round=job["round"],scene=job.get('scene_progress',{}).get('id'))
        return execute


    def load(self, state):
        job = self.store.get("jobs", state["job_id"])
        book = self.store.get("books", job["book_id"])
        revision = self.store.get("revisions", job["revision"]) if job["revision"] else dict(chapters=[],facts=[])
        return job, book, revision


    def context(self, job, book, revision, chapter=None):
        return self.context_builder.build(job,book,revision,chapter)

