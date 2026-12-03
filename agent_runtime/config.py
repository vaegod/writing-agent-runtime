from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _optional_int_env(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _csv_env(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = os.getenv(name)
    if value is None:
        return default
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    return items or default


@dataclass(frozen=True)
class AgentSettings:
    workspace_root: Path
    story_root: Path
    skills_root: Path
    api_key: str
    base_url: str
    chat_model: str
    embedding_model: str
    embedding_dimensions: int | None
    embedding_batch_size: int
    embedding_enabled: bool
    memory_auto_index: bool
    memory_background_index: bool
    memory_index_dir: Path
    agent_enable_thinking: bool
    agent_thinking_phases: tuple[str, ...]
    agent_thinking_chat: bool
    agent_temperature: float
    agent_max_tokens: int
    request_timeout: float
    max_retries: int
    python_executable: str
    powershell_executable: str
    max_skill_chars: int = 70_000
    run_max_calls: int = 80
    run_max_tokens: int = 2_000_000
    run_max_revisions: int = 2
    chapter_revision_threshold: int = 8000
    offline: bool = False
    writing_quality_checks: bool = True
    review_mode: Literal["single", "committee"] = "single"
    chapter_rag_enabled: bool = True
    chapter_embedding_base_url: str = ""
    chapter_embedding_api_key: str = ""
    chapter_local_bge: bool = False

    @property
    def remote_calls_disabled(self) -> bool:
        return self.offline or (self.workspace_root / ".agent_offline").is_file()

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key.strip()) and self.api_key.strip() not in {
            "your_api_key",
            "sk-your-key",
        }


def load_settings(workspace_root: Path | None = None) -> AgentSettings:
    root = (workspace_root or Path(__file__).resolve().parents[1]).resolve()
    _load_local_dotenv(root / ".env")
    powershell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    return AgentSettings(
        workspace_root=root,
        chapter_rag_enabled=_bool_env("AGENT_CHAPTER_RAG_ENABLED", True),
        chapter_embedding_base_url=os.getenv("AGENT_CHAPTER_EMBEDDING_BASE_URL", "").strip(),
        chapter_embedding_api_key=os.getenv("AGENT_CHAPTER_EMBEDDING_API_KEY", "").strip(),
        chapter_local_bge=_bool_env("AGENT_CHAPTER_BGE_LOCAL", False),
        story_root=(root / "短篇").resolve(),
        skills_root=(root / "skills").resolve(),
        api_key=os.getenv("OPENAI_COMPATIBLE_API_KEY", "").strip(),
        base_url=os.getenv("OPENAI_COMPATIBLE_BASE_URL", "https://api.siliconflow.cn/v1").strip(),
        chat_model=os.getenv("CHAT_MODEL", "Qwen/Qwen3.6-35B-A3B").strip(),
        embedding_model=os.getenv("EMBEDDING_MODEL", "BAAI/bge-m3").strip(),
        embedding_dimensions=_optional_int_env("EMBEDDING_DIMENSIONS"),
        embedding_batch_size=max(_int_env("EMBEDDING_BATCH_SIZE", 16), 1),
        embedding_enabled=_bool_env("AGENT_EMBEDDING_ENABLED", True),
        memory_auto_index=_bool_env("AGENT_MEMORY_AUTO_INDEX", False),
        memory_background_index=_bool_env("AGENT_MEMORY_BACKGROUND_INDEX", True),
        memory_index_dir=(root / (os.getenv("MEMORY_INDEX_DIR", ".agent_memory").strip() or ".agent_memory")).resolve(),
        agent_enable_thinking=_bool_env("AGENT_ENABLE_THINKING", False),
        agent_thinking_phases=_csv_env(
            "AGENT_THINKING_PHASES",
            ("topic", "package", "setting", "outline", "review"),
        ),
        agent_thinking_chat=_bool_env("AGENT_THINKING_CHAT", False),
        agent_temperature=_float_env("AGENT_TEMPERATURE", 0.4),
        agent_max_tokens=_int_env("AGENT_MAX_TOKENS", 4096),
        request_timeout=_float_env("AGENT_REQUEST_TIMEOUT", 120.0),
        max_retries=max(_int_env("AGENT_MAX_RETRIES", 2), 0),
        python_executable=sys.executable,
        powershell_executable=powershell,
        run_max_calls=max(_int_env("AGENT_RUN_MAX_CALLS", 80), 1),
        run_max_tokens=max(_int_env("AGENT_RUN_MAX_TOKENS", 2_000_000), 1),
        run_max_revisions=max(_int_env("AGENT_RUN_MAX_REVISIONS", 2), 0),
        chapter_revision_threshold=max(_int_env("AGENT_CHAPTER_REVISION_THRESHOLD", 8000), 1),
        offline=_bool_env("AGENT_OFFLINE", False) or (root / ".agent_offline").is_file(),
        review_mode="committee" if os.getenv("AGENT_REVIEW_MODE", "").strip().lower() == "committee" else "single",
    )


def _load_local_dotenv(path: Path) -> None:
    """Load simple KEY=VALUE entries without adding a runtime dependency."""

    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"\'')
        if key and key not in os.environ:
            os.environ[key] = value
