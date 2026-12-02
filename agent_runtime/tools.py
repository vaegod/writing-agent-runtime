from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AgentSettings
from .state import StateStore


class ToolError(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    script: Path
    kind: str
    phases: tuple[str, ...]
    writes: bool = False


@dataclass(frozen=True)
class ToolResult:
    name: str
    ok: bool
    exit_code: int | None
    stdout: str
    stderr: str
    report_path: str | None
    skipped: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "report_path": self.report_path,
            "skipped": self.skipped,
        }


class ToolRegistry:
    def __init__(self, settings: AgentSettings) -> None:
        self.settings = settings
        root = settings.workspace_root
        self.specs = {
            "check_character_names": ToolSpec(
                "check_character_names",
                root / "scripts" / "check-character-names.ps1",
                "powershell",
                ("setting", "review"),
            ),
            "title_audit": ToolSpec(
                "title_audit",
                root / "scripts" / "runtime-checks" / "title_audit.py",
                "python",
                ("package", "review"),
            ),
            "word_count": ToolSpec(
                "word_count",
                root / "skills" / "fanqie-short-story" / "scripts" / "word-count.py",
                "python",
                ("review",),
            ),
            "compliance_preflight": ToolSpec(
                "compliance_preflight",
                settings.skills_root / "story-fanqie-compliance" / "scripts" / "fanqie_preflight.py",
                "python",
                ("review",),
            ),
            "prose_regression": ToolSpec(
                "prose_regression",
                root / "scripts" / "runtime-checks" / "compare_prose.py",
                "python",
                ("review",),
            ),
            "duplicate_scan": ToolSpec(
                "duplicate_scan",
                root / "scripts" / "detect-duplicate-content.py",
                "python",
                ("review", "submission"),
            ),
            "build_submission_package": ToolSpec(
                "build_submission_package",
                root / "scripts" / "build-submission-package.ps1",
                "powershell",
                ("submission",),
                writes=True,
            ),
        }

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.specs))

    def run(
        self,
        name: str,
        *,
        project_dir: Path,
        phase: str,
        params: dict[str, Any] | None = None,
        store: StateStore | None = None,
    ) -> ToolResult:
        params = params or {}
        if name not in self.specs:
            raise ToolError(f"Tool is not registered: {name}")
        spec = self.specs[name]
        if phase not in spec.phases:
            raise ToolError(f"Tool {name} is not allowed in phase {phase}")
        project_dir = project_dir.resolve()
        if not _within(self.settings.workspace_root, project_dir):
            raise ToolError(f"Project directory is outside workspace: {project_dir}")
        if not spec.script.is_file():
            raise ToolError(f"Tool script not found: {spec.script}")
        if name == "check_character_names" and not params.get("names"):
            return ToolResult(name, True, None, "No character names supplied; skipped.", "", None, True)

        command = self._command(name, spec, project_dir, params, store)
        try:
            completed = subprocess.run(
                command,
                cwd=self.settings.workspace_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
                timeout=max(self.settings.request_timeout, 30.0),
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            result = ToolResult(name, False, None, _text(exc.stdout), _text(exc.stderr) or "timeout", None)
        except OSError as exc:
            result = ToolResult(name, False, None, "", str(exc), None)
        else:
            result = ToolResult(
                name,
                completed.returncode == 0,
                completed.returncode,
                completed.stdout,
                completed.stderr,
                None,
            )

        if store is not None:
            report_path = store.report_path(f"tool_{name}_{len(store.load().tool_results) + 1}")
            report_path.write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            result = ToolResult(
                result.name,
                result.ok,
                result.exit_code,
                result.stdout,
                result.stderr,
                str(report_path),
                result.skipped,
            )
        return result

    def _command(
        self,
        name: str,
        spec: ToolSpec,
        project_dir: Path,
        params: dict[str, Any],
        store: StateStore | None,
    ) -> list[str]:
        if spec.kind == "powershell":
            if name == "build_submission_package":
                return [
                    self.settings.powershell_executable,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(spec.script),
                    "-StoryDir",
                    str(project_dir),
                    "-SettingFile",
                    str(self._project_file(project_dir, params.get("setting_path", "设定.md"))),
                ]
            if name == "check_character_names":
                names = params.get("names")
                if not isinstance(names, list) or not all(isinstance(item, str) for item in names):
                    raise ToolError("check_character_names expects a list of strings")
                command = [
                    self.settings.powershell_executable,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(spec.script),
                    "-Names",
                    ",".join(names),
                    "-ExcludePath",
                    str(project_dir),
                ]
                return command
        if spec.kind == "python":
            if name == "compliance_preflight":
                target = self._project_file(project_dir, params.get("path", "正文.md"))
                return [self.settings.python_executable, str(spec.script), str(target), "--json"]
            if name == "title_audit":
                titles = params.get("titles")
                if not isinstance(titles, list) or not all(isinstance(item, str) for item in titles):
                    raise ToolError("title_audit expects a list of strings")
                if store is None:
                    raise ToolError("title_audit requires a state store")
                input_path = store.input_path("titles.txt")
                input_path.write_text("\n".join(titles) + "\n", encoding="utf-8")
                return [self.settings.python_executable, str(spec.script), "--file", str(input_path), "--json"]
            if name == "word_count":
                target = self._project_file(project_dir, params.get("path", "正文.md"))
                return [self.settings.python_executable, str(spec.script), str(target)]
            if name == "prose_regression":
                before = self._project_file(project_dir, params.get("before"))
                after = self._project_file(project_dir, params.get("after"))
                command = [self.settings.python_executable, str(spec.script), str(before), str(after)]
                facts = params.get("facts") or []
                if not isinstance(facts, list) or not all(isinstance(item, str) for item in facts):
                    raise ToolError("prose_regression facts must be a list of strings")
                for fact in facts:
                    command.extend(["--fact", fact])
                return command
            if name == "duplicate_scan":
                target = self._project_file(project_dir, params.get("path", "正文.md"))
                return [self.settings.python_executable, str(spec.script), str(target), "--json"]
        raise ToolError(f"Unsupported command shape for tool: {name}")

    @staticmethod
    def _project_file(project_dir: Path, value: Any) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise ToolError("A project-relative file path is required")
        candidate = Path(value)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (project_dir / candidate).resolve()
        if not _within(project_dir, resolved):
            raise ToolError(f"Tool path is outside project directory: {value}")
        if not resolved.is_file():
            raise ToolError(f"Tool input file not found: {resolved}")
        return resolved


def _within(root: Path, child: Path) -> bool:
    try:
        child.relative_to(root)
    except ValueError:
        return False
    return True


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)
