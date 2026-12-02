from __future__ import annotations

from pathlib import Path
from typing import Literal

from .service import AgentError, AgentService
from .tools import ToolError

try:
    from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, Field
except ImportError:  # pragma: no cover - optional until the API server is started.
    BackgroundTasks = object  # type: ignore[assignment,misc]
    FastAPI = None  # type: ignore[assignment,misc]
    HTTPException = RuntimeError  # type: ignore[assignment,misc]
    Request = object  # type: ignore[assignment,misc]
    StaticFiles = None  # type: ignore[assignment,misc]
    BaseModel = object  # type: ignore[assignment,misc]

    def Field(*args, **kwargs):  # type: ignore[no-untyped-def]
        return None


class InitialPlanRequest(BaseModel):
    clean_title: str | None = None
    lead: str | None = None
    setting_markdown: str | None = None
    outline_markdown: str | None = None
    section_count: int | None = Field(None, ge=1, le=12)
    character_names: list[str] = []


class CreateRunRequest(BaseModel):
    premise: str = Field(..., min_length=1)
    title_hint: str | None = None
    genre_hint: str | None = None
    explore_topics: bool = False
    initial_plan: InitialPlanRequest | None = None
    target_chars: int | None = Field(None, ge=100, le=1000000)
    knowledge_gates: list[dict] = []
    workflow_mode: Literal["simple", "advanced"] = "simple"
    chapter_count: int = Field(3, ge=1, le=12)
    narrative_pov: Literal["first_person","third_person"] = "first_person"
    narrator_name: str = Field("", max_length=40)


class ChapterRewriteRequest(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=6000)
    expected_revision: int = Field(..., ge=0)


class ChapterPlanRequest(BaseModel):
    chapter_count: int = Field(..., ge=1, le=12)
    target_chars: int | None = Field(None, ge=100, le=1000000)
    instruction: str = Field("", max_length=6000)
    expected_revision: int = Field(..., ge=0)


class VersionWriteRequest(BaseModel):
    expected_revision: int = Field(..., ge=0)


class AdvanceRequest(BaseModel):
    feedback: str | None = None
    prompt: str | None = None
    scope: Literal["stage", "step"] = "stage"


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=6000)


class MemoryRebuildRequest(BaseModel):
    force: bool = False


class StoryExtractRequest(BaseModel):
    source: str | None = Field(None, min_length=1, max_length=100)
    sources: list[str] | None = None
    expected_revision: int | None = Field(None, ge=0)


class EventConfirmRequest(BaseModel):
    event_ids: list[str] = []
    reject_ids: list[str] = []
    updates: list[dict] = []
    relations: list[dict] = []
    coverage: list[dict] = []
    add_events: list[dict] = []
    expected_revision: int = Field(..., ge=0)


class ChangeImpactRequest(BaseModel):
    from_section: int | None = Field(None, ge=1, le=1000)
    global_scope: bool = False
    enabled: bool | None = None
    expected_revision: int = Field(..., ge=0)


class FocusedEditRequest(BaseModel):
    target: Literal["package", "setting"]
    instruction: str = Field(..., min_length=1, max_length=6000)
    title_only: bool = False
    editable_sections: list[int] | None = None


class ApplyRequest(BaseModel):
    expected_revision: int | None = Field(None, ge=0)


class BudgetRequest(BaseModel):
    max_calls: int = Field(..., ge=1, le=10000)
    max_tokens: int = Field(..., ge=1, le=100000000)


class ReviewDecisionRequest(BaseModel):
    decision: Literal["accept", "revise"]
    reason: str = Field(..., min_length=1, max_length=6000)
    expected_revision: int | None = None


class ApprovalRequest(BaseModel):
    checkpoint: Literal["outline", "final_submission"]
    decision: Literal["approve", "revise"]
    feedback: str | None = None
    auto_continue: bool = False
    review: bool = True
    compliance: bool = True
    repair: bool = True


class AutomaticRequest(BaseModel):
    expected_revision: int = Field(..., ge=0)
    review: bool = True
    compliance: bool = True
    force_review: bool = False
    repair: bool = True


class RevisionAdoptRequest(BaseModel):
    candidate_id: str = Field(...,min_length=1,max_length=40)
    expected_revision: int = Field(...,ge=0)
    export: bool = True


class IssueDismissRequest(BaseModel):
    kind: Literal["editorial","compliance"]
    index: int = Field(...,ge=0)
    reason: str = Field(...,min_length=10,max_length=2000)
    expected_revision: int = Field(...,ge=0)


def create_app(service: AgentService | None = None):
    if FastAPI is None:
        raise RuntimeError("Install fastapi and pydantic to start the Agent API")
    service = service or AgentService()
    app = FastAPI(title="Qwen Short Story Agent", version="0.2.0")

    @app.middleware("http")
    async def disable_frontend_cache(request: Request, call_next):
        """Keep the local development UI from retaining an older disabled-input script."""
        if request.method not in {'GET','HEAD','OPTIONS'} and (service.settings.workspace_root / '.agent_v2' / 'v2-default.enabled').exists():
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=410,content={'detail':'项目已切换V2，旧接口仅供读取。请使用双击启动入口打开新工作台。'})
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
        return response

    @app.get("/api/health")
    def health() -> dict[str, object]:
        memory = service.memory_status()
        return {
            "status": "ok",
            "provider": "siliconflow",
            "model": service.settings.chat_model,
            "thinking_enabled": service.settings.agent_enable_thinking,
            "thinking_policy": "adaptive",
            "thinking_phases": list(service.settings.agent_thinking_phases),
            "thinking_chat": service.settings.agent_thinking_chat,
            "api_key_configured": service.settings.has_api_key,
            "offline": service.settings.remote_calls_disabled,
            "skills": len(service.registry.names()),
            "tools": list(service.tools.names()),
            "memory": {
                "enabled": True,
                "semantic_enabled": service.settings.embedding_enabled and not service.settings.remote_calls_disabled,
                "auto_index": service.settings.memory_auto_index,
                "mode": memory.get("mode"),
                "embedding_model": service.settings.embedding_model,
                "indexed_chunks": memory.get("indexed_chunks", 0),
                "indexing": memory.get("indexing", False),
                "background_error": memory.get("background_error"),
                "source": "短篇/选题库/投稿记录/拆文库",
            },
        }

    @app.post("/api/runs", status_code=201)
    def create_run(request: CreateRunRequest) -> dict[str, object]:
        try:
            return service.create_run(
                premise=request.premise,
                title_hint=request.title_hint,
                genre_hint=request.genre_hint,
                explore_topics=request.explore_topics,
                initial_plan=request.initial_plan.model_dump(exclude_none=True) if request.initial_plan else None,
                target_chars=request.target_chars,
                knowledge_gates=request.knowledge_gates,
                workflow_mode=request.workflow_mode,
                chapter_count=request.chapter_count,
                narrative_pov=request.narrative_pov, narrator_name=request.narrator_name,
            ).to_dict()
        except AgentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, object]:
        try:
            return service.get_state(run_id).to_dict()
        except (AgentError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/artifacts")
    def get_artifacts(run_id: str) -> dict[str, object]:
        try:
            return service.get_artifacts(run_id)
        except (AgentError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/offline-check")
    def offline_check(run_id: str) -> dict[str, object]:
        try:
            return service.offline_check(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/artifacts/{key}")
    def get_artifact(run_id: str, key: str) -> dict[str, str]:
        try:
            return service.get_artifact(run_id, key)
        except (AgentError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/format-body")
    def format_body(run_id: str) -> dict[str, object]:
        try:
            return service.format_body(run_id)
        except (AgentError, FileNotFoundError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/conversation")
    def get_conversation(run_id: str, phase: str | None = None) -> dict[str, object]:
        try:
            return service.get_conversation(run_id, phase)
        except (AgentError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/chat")
    def chat_run(run_id: str, request: ChatRequest) -> dict[str, object]:
        try:
            return service.chat(run_id, request.message)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ToolError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/chat/{message_id}/apply")
    def apply_chat_result(run_id: str, message_id: str, request: ApplyRequest | None = None) -> dict[str, object]:
        try:
            return service.apply_chat_message(run_id, message_id, request.expected_revision if request else None)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ToolError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/focused-edit")
    def focused_edit(run_id: str, request: FocusedEditRequest) -> dict[str, object]:
        try:
            return service.request_targeted_edit(run_id, request.target, request.instruction,
                                                 title_only=request.title_only, editable_sections=request.editable_sections)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ToolError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.put("/api/runs/{run_id}/budget")
    def update_budget(run_id: str, request: BudgetRequest) -> dict[str, object]:
        try:
            return service.set_budget(run_id, request.max_calls, request.max_tokens).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/review-decision")
    def review_decision(run_id: str, request: ReviewDecisionRequest) -> dict[str, object]:
        try:
            return service.decide_review(run_id, request.decision, request.reason, request.expected_revision).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/memory/search")
    def search_run_memory(run_id: str, query: str, limit: int = 6) -> dict[str, object]:
        try:
            return service.search_memory(run_id, query, limit)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AgentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/memory/rebuild")
    def rebuild_run_memory(run_id: str, request: MemoryRebuildRequest) -> dict[str, object]:
        try:
            return service.rebuild_memory(run_id, force=request.force)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AgentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/story-state")
    def get_story_state(run_id: str) -> dict[str, object]:
        try:
            return service.get_story_state(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/story-state/extract")
    def extract_story_source(run_id: str, request: StoryExtractRequest) -> dict[str, object]:
        try:
            return service.extract_story_source(run_id, request.source, sources=request.sources,
                                                expected_revision=request.expected_revision)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/story-state/confirm")
    def confirm_events(run_id: str, request: EventConfirmRequest):
        try:
            return service.confirm_story_events(run_id, **request.model_dump())
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, KeyError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/change-impact")
    def change_impact(run_id: str):
        try:
            return service.get_change_impact(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/change-impact")
    def configure_impact(run_id: str, request: ChangeImpactRequest):
        try:
            return service.configure_change_impact(run_id, **request.model_dump())
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/advance", status_code=202)
    def advance_run(
        run_id: str,
        request: AdvanceRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, object]:
        try:
            if service.get_state(run_id).input.get("automatic", {}).get("active"):
                raise AgentError("自动推进正在运行，请先暂停。")
            state = service._prepare_advance(run_id, request.feedback, request.prompt)
        except (AgentError, FileNotFoundError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        background_tasks.add_task(_advance_task, service, state.run_id, request.scope)
        return state.to_dict()

    @app.post("/api/runs/{run_id}/writing-quality")
    def check_writing_quality(run_id: str):
        try:
            return service.get_writing_quality(run_id)
        except (AgentError,ValueError,OSError,FileNotFoundError) as exc:
            raise HTTPException(status_code=409,detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/review-issues/dismiss")
    def dismiss_review_issue(run_id:str, request:IssueDismissRequest):
        try:
            return service.dismiss_review_issue(run_id,request.kind,request.index,request.reason,request.expected_revision).to_dict()
        except (AgentError,ValueError,OSError,FileNotFoundError) as exc:
            raise HTTPException(status_code=409,detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/automatic", status_code=202)
    def start_automatic(run_id: str, request: AutomaticRequest, background_tasks: BackgroundTasks):
        try:
            if service.get_state(run_id).input.get("automatic", {}).get("active"):
                raise AgentError("自动推进已经启动，请勿重复提交。")
            state = service.prepare_automatic(run_id, request.expected_revision, review=request.review, compliance=request.compliance, force_review=request.force_review,repair=request.repair)
        except (AgentError, FileNotFoundError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        background_tasks.add_task(_automatic_task, service, run_id, state.input["automatic"]["token"])
        return state.to_dict()

    @app.post("/api/runs/{run_id}/automatic/pause")
    def pause_automatic(run_id: str):
        try:
            return service.request_automatic_pause(run_id).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/revision")
    def revision_preview(run_id:str):
        try:
            return service.revision_preview(run_id)
        except (AgentError,ValueError,OSError,FileNotFoundError) as exc:
            raise HTTPException(status_code=409,detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/revision/adopt")
    def adopt_revision(run_id:str,request:RevisionAdoptRequest):
        try:
            return service.adopt_automatic_revision(run_id,request.candidate_id,request.expected_revision,request.export).to_dict()
        except (AgentError,ValueError,OSError,FileNotFoundError) as exc:
            raise HTTPException(status_code=409,detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/revision/discard")
    def discard_revision(run_id:str,request:VersionWriteRequest):
        try:
            return service.discard_automatic_revision(run_id,request.expected_revision).to_dict()
        except (AgentError,ValueError,OSError,FileNotFoundError) as exc:
            raise HTTPException(status_code=409,detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/approval")
    def approve_run(
        run_id: str,
        request: ApprovalRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, object]:
        try:
            state = service.approve(
                run_id,
                checkpoint=request.checkpoint,
                decision=request.decision,
                feedback=request.feedback,
                auto_advance=False,
            )
            if request.decision == "approve" and request.checkpoint == "outline" and request.auto_continue:
                state = service.prepare_automatic(run_id, state.revision, review=request.review, compliance=request.compliance,repair=request.repair)
                background_tasks.add_task(_automatic_task, service, run_id, state.input["automatic"]["token"])
            elif (request.decision == "approve" and request.checkpoint == "final_submission"
                    and state.input.get("workflow_mode") != "simple"):
                state = service._prepare_advance(run_id, request.feedback)
                background_tasks.add_task(_advance_task, service, run_id)
        except (AgentError, FileNotFoundError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return state.to_dict()

    @app.get("/api/runs/{run_id}/chapters")
    def chapters(run_id: str):
        try:
            state = service.get_state(run_id)
            from .story_state import body_sections
            body = service._artifact_text(state, "body", allow_missing=True)
            return {"run_revision": state.revision, "chapters": [{"number": n, "content": content,
                **state.draft.get("chapters", {}).get(str(n), {})} for n, content in body_sections(body).items()]}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/chapters/{number}/rewrite")
    def rewrite_chapter(run_id: str, number: int, request: ChapterRewriteRequest):
        try:
            return service.propose_chapter_rewrite(run_id, number, request.instruction, request.expected_revision)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/candidates/{candidate_id}/adopt")
    def adopt_candidate(run_id: str, candidate_id: str, request: VersionWriteRequest):
        try:
            return service.adopt_chapter_candidate(run_id, candidate_id, request.expected_revision)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/versions")
    def versions(run_id: str, chapter_number: int | None = None):
        try:
            return service.chapter_versions(run_id, chapter_number)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/versions/{version_id}/restore")
    def restore_version(run_id: str, version_id: str, request: VersionWriteRequest):
        try:
            return service.restore_chapter_version(run_id, version_id, request.expected_revision).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/versions/{version_id}")
    def version_content(run_id: str, version_id: str):
        try:
            state = service.get_state(run_id)
            row = next((v for v in service.chapter_versions(run_id)["versions"] if v["id"] == version_id), None)
            if row is None:
                raise AgentError("Unknown version")
            from .tools import ToolRegistry
            import json
            from .story_state import text_hash
            saved = json.loads(ToolRegistry._project_file(Path(state.project_dir), row["path"]).read_text(encoding="utf-8"))
            if text_hash(saved["content"]) != row["content_hash"]:
                raise AgentError("Version integrity check failed")
            return saved
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.put("/api/runs/{run_id}/chapter-plan")
    def resize_chapter_plan(run_id: str, request: ChapterPlanRequest):
        try:
            return service.resize_chapter_plan(run_id, request.chapter_count, request.target_chars,
                request.instruction, request.expected_revision).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/discard-partial")
    def discard_partial(run_id: str, request: VersionWriteRequest):
        try:
            return service.discard_chapter_partial(run_id, request.expected_revision).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/export")
    def export_story(run_id: str):
        try:
            return service.export_simple_story(run_id).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (AgentError, ValueError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: str) -> dict[str, object]:
        try:
            return service.cancel(run_id).to_dict()
        except (AgentError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/recover")
    def recover_run(run_id: str) -> dict[str, object]:
        try:
            return service.recover_interrupted_run(run_id).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AgentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/advanced")
    def advanced_frontend():
        from fastapi.responses import FileResponse
        return FileResponse(Path(__file__).resolve().parent / "static" / "advanced.html")

    static_dir = Path(__file__).resolve().parent / "static"
    if StaticFiles is not None and static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=static_dir), name="frontend-assets")
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")

    return app


def _advance_task(service: AgentService, run_id: str, scope: str = "stage") -> None:
    try:
        if scope == "stage":
            service.advance_stage_running(run_id)
        else:
            service.advance_running(run_id)
    except AgentError:
        # The service persists the blocked state and error; the client polls it.
        return


def _automatic_task(service: AgentService, run_id: str, token: str) -> None:
    try:
        service.run_automatic(run_id, token)
    except AgentError:
        return


app = create_app()
