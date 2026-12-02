from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from .models import RunState, utc_now
from .locking import file_lock


class StateConflictError(ValueError):
    pass


class StateStore:
    def __init__(self, project_dir: Path) -> None:
        self.project_dir = project_dir.resolve()
        self.agent_dir = self.project_dir / ".agent"
        self.state_path = self.agent_dir / "state.json"
        self.events_path = self.agent_dir / "events.jsonl"
        self.reports_dir = self.agent_dir / "reports"
        self.input_dir = self.agent_dir / "input"

    def load(self) -> RunState:
        if not self.state_path.is_file():
            raise FileNotFoundError(f"Run state not found: {self.state_path}")
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        return RunState.from_dict(payload)

    def save(self, state: RunState) -> None:
        with file_lock(self.agent_dir / "state.lock", timeout=2):
            if self.state_path.is_file():
                current = json.loads(self.state_path.read_text(encoding="utf-8"))
                if int(current.get("revision", 0)) != state.revision:
                    raise StateConflictError("State changed since it was read; reload before saving")
            state.revision += 1
            try:
                self._save_locked(state)
            except Exception:
                state.revision -= 1
                raise

    def _save_locked(self, state: RunState) -> None:
        state.validate()
        state.touch()
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(f"state.{uuid.uuid4().hex}.tmp")
        temporary.write_text(
            json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        for attempt in range(3):
            try:
                os.replace(temporary, self.state_path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def event(self, event_type: str, state: RunState, **details: Any) -> None:
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "timestamp": utc_now(),
            "event": event_type,
            "run_id": state.run_id,
            "phase": state.phase,
            "status": state.status,
            **details,
        }
        with self.events_path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def report_path(self, name: str, suffix: str = ".json") -> Path:
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in name)
        return self.reports_dir / f"{safe}{suffix}"

    def input_path(self, name: str) -> Path:
        self.input_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in name)
        return self.input_dir / safe


class RunRepository:
    def __init__(self, story_root: Path) -> None:
        self.story_root = story_root.resolve()
        self.story_root.mkdir(parents=True, exist_ok=True)

    def create(
        self,
        *,
        premise: str,
        title_hint: str | None,
        genre_hint: str | None,
    ) -> tuple[RunState, StateStore]:
        run_id = f"{utc_now().replace(':', '').replace('+00:00', 'Z')}_{uuid.uuid4().hex[:8]}"
        folder_slug = _slugify(title_hint or "untitled")
        project_dir = self.story_root / f"agent_{run_id}_{folder_slug}"
        project_dir.mkdir(parents=True, exist_ok=False)
        store = StateStore(project_dir)
        state = RunState.new(
            run_id=run_id,
            project_dir=str(project_dir),
            premise=premise,
            title_hint=title_hint,
            genre_hint=genre_hint,
        )
        store.save(state)
        store.event("run_created", state)
        return state, store

    def find(self, run_id: str) -> tuple[RunState, StateStore]:
        for attempt in range(5):
            for project_dir in sorted(self.story_root.iterdir()):
                if not project_dir.is_dir():
                    continue
                state_path = project_dir / ".agent" / "state.json"
                if not state_path.is_file():
                    continue
                try:
                    payload = json.loads(state_path.read_text(encoding="utf-8"))
                    if payload.get("run_id") == run_id:
                        store = StateStore(project_dir)
                        return store.load(), store
                except (OSError, ValueError, KeyError):
                    continue
            if attempt < 4:
                time.sleep(0.01 * (attempt + 1))
        raise FileNotFoundError(f"Run not found: {run_id}")


def _slugify(value: str) -> str:
    result = "".join(char if char.isalnum() or "\u4e00" <= char <= "\u9fff" else "_" for char in value)
    result = "_".join(part for part in result.split("_") if part)
    return result[:48] or "untitled"
