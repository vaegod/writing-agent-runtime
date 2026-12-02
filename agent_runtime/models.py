from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

PHASES = ("topic", "package", "setting", "outline", "draft", "review", "submission")
STATUSES = (
    "created",
    "running",
    "cancelling",
    "waiting_approval",
    "blocked",
    "completed",
    "cancelled",
)
CHECKPOINTS = ("outline", "final_submission")
STAGES = ("planning", "drafting", "revision", "export")
STAGE_LABELS = {"planning": "创作规划", "drafting": "分段写作", "revision": "审查与修订", "export": "确认导出"}
PHASE_STAGE = {**{phase: "planning" for phase in PHASES[:4]},
               "draft": "drafting", "review": "revision", "submission": "export"}
SUBSTEP_LABELS = {"topic": "选题发散", "package": "标题与导语初稿", "setting": "人物与故事设定",
                  "outline": "大纲与人工确认", "draft": "逐节写作", "review": "检查、修订与复检", "submission": "导出稿件"}


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class RunState:
    schema_version: str
    run_id: str
    project_dir: str
    phase: str
    status: str
    revision: int = 0
    input: dict[str, Any] = field(default_factory=dict)
    selected_skills: list[dict[str, Any]] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    model: dict[str, Any] = field(default_factory=dict)
    draft: dict[str, Any] = field(default_factory=dict)
    working_memory: dict[str, Any] = field(default_factory=dict)
    story_state: dict[str, Any] = field(default_factory=dict)
    conversations: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)

    @classmethod
    def new(
        cls,
        *,
        run_id: str,
        project_dir: str,
        premise: str,
        title_hint: str | None,
        genre_hint: str | None,
    ) -> "RunState":
        return cls(
            schema_version="1.1",
            run_id=run_id,
            project_dir=project_dir,
            phase="topic",
            status="created",
            input={
                "premise": premise,
                "title_hint": title_hint,
                "genre_hint": genre_hint,
            },
            model={"provider": "siliconflow", "model": "Qwen/Qwen3.5-35B-A3B"},
            working_memory={
                "version": 1,
                "summary": premise,
                "confirmed_facts": [],
                "user_preferences": [],
                "open_questions": [],
                "next_action": "完成选题并确认故事方向",
                "recent_turns": [],
                "turn_count": 0,
                "updated_at": utc_now(),
            },
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RunState":
        state = cls(
            schema_version=str(payload.get("schema_version", "1.0")),
            run_id=str(payload["run_id"]),
            project_dir=str(payload["project_dir"]),
            phase=str(payload["phase"]),
            status=str(payload["status"]),
            revision=int(payload.get("revision", 0)),
            input=dict(payload.get("input") or {}),
            selected_skills=list(payload.get("selected_skills") or []),
            artifacts=dict(payload.get("artifacts") or {}),
            checkpoints=list(payload.get("checkpoints") or []),
            tool_results=list(payload.get("tool_results") or []),
            model=dict(payload.get("model") or {}),
            draft=dict(payload.get("draft") or {}),
            working_memory=dict(payload.get("working_memory") or {}),
            story_state=dict(payload.get("story_state") or {}),
            conversations={
                str(phase): list(messages or [])
                for phase, messages in (payload.get("conversations") or {}).items()
                if isinstance(messages, list)
            },
            errors=list(payload.get("errors") or []),
            created_at=str(payload.get("created_at") or utc_now()),
            updated_at=str(payload.get("updated_at") or utc_now()),
        )
        state.validate()
        state.ensure_working_memory()
        return state

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "project_dir": self.project_dir,
            "phase": self.phase,
            "stage": PHASE_STAGE[self.phase],
            "stage_label": STAGE_LABELS[PHASE_STAGE[self.phase]],
            "substep_label": SUBSTEP_LABELS[self.phase],
            "status": self.status,
            "revision": self.revision,
            "input": self.input,
            "selected_skills": self.selected_skills,
            "artifacts": self.artifacts,
            "checkpoints": self.checkpoints,
            "tool_results": self.tool_results,
            "model": self.model,
            "draft": self.draft,
            "working_memory": self.working_memory,
            "story_state": self.story_state,
            "conversations": self.conversations,
            "errors": self.errors,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def validate(self) -> None:
        if self.phase not in PHASES:
            raise ValueError(f"Invalid phase: {self.phase}")
        if self.status not in STATUSES:
            raise ValueError(f"Invalid status: {self.status}")
        if any(phase not in PHASES for phase in self.conversations):
            raise ValueError("Invalid conversation phase")

    def touch(self) -> None:
        self.updated_at = utc_now()

    def ensure_working_memory(self) -> None:
        """Backfill the durable story memory for runs created by older versions."""
        defaults: dict[str, Any] = {
            "version": 1,
            "summary": str(self.input.get("premise", "")),
            "confirmed_facts": [],
            "user_preferences": [],
            "open_questions": [],
            "next_action": "继续当前阶段",
            "recent_turns": [],
            "turn_count": 0,
            "updated_at": utc_now(),
        }
        for key, value in defaults.items():
            if key not in self.working_memory:
                self.working_memory[key] = value
        if not self.working_memory.get("turn_count"):
            all_messages = [
                message
                for messages in self.conversations.values()
                for message in messages
                if isinstance(message, dict)
            ]
            if all_messages:
                self.working_memory["turn_count"] = len(all_messages)
                latest_user = next(
                    (item for item in reversed(all_messages) if item.get("role") == "user"),
                    None,
                )
                latest_agent = next(
                    (item for item in reversed(all_messages) if item.get("role") == "assistant"),
                    None,
                )
                if latest_user:
                    self.working_memory["last_user_request"] = str(latest_user.get("content", ""))[:1_000]
                if latest_agent:
                    self.working_memory["last_agent_reply"] = str(latest_agent.get("content", ""))[:1_200]
                self.working_memory["last_phase"] = self.phase
                self.working_memory["recent_turns"] = [
                    {
                        "phase": str(item.get("phase", self.phase)),
                        "user": str(item.get("content", ""))[:500] if item.get("role") == "user" else "",
                        "agent": str(item.get("content", ""))[:700] if item.get("role") == "assistant" else "",
                        "created_at": str(item.get("created_at", "")),
                    }
                    for item in all_messages[-6:]
                ]
        approved = [
            str(item.get("name"))
            for item in self.checkpoints
            if item.get("status") == "approved" and item.get("name")
        ]
        if approved and not self.working_memory.get("confirmed_facts"):
            self.working_memory["confirmed_facts"] = [f"已通过人工确认：{name}" for name in approved]
        if self.status == "completed":
            self.working_memory["next_action"] = "故事已完成，可继续审查或讨论"
        elif self.status == "waiting_approval":
            pending = next(
                (item.get("name") for item in reversed(self.checkpoints) if item.get("status") == "pending"),
                "人工确认",
            )
            self.working_memory["next_action"] = f"等待{pending}确认"
