from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, Callable

from .config import AgentSettings


class ProviderError(RuntimeError):
    pass


class ChatProvider(Protocol):
    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
        json_mode: bool = False,
        enable_thinking: bool | None = None,
    ) -> "ProviderResponse": ...


class EmbeddingProvider(Protocol):
    def embed(self, texts: list[str]) -> "EmbeddingResponse": ...


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    prompt_hash: str
    latency_ms: float
    usage: dict[str, int] = field(default_factory=dict)
    model: str = ""
    finish_reason: str | None = None


@dataclass(frozen=True)
class EmbeddingResponse:
    vectors: list[list[float]]
    latency_ms: float
    usage: dict[str, int] = field(default_factory=dict)
    model: str = ""


class SiliconFlowProvider:
    """Thin SiliconFlow OpenAI-compatible adapter; the SDK is imported lazily."""

    def __init__(self, settings: AgentSettings) -> None:
        self.settings = settings
        self._client: Any | None = None

    @property
    def client(self) -> Any:
        if self.settings.remote_calls_disabled:
            raise ProviderError("Offline mode: remote model and embedding calls are disabled")
        if not self.settings.has_api_key:
            raise ProviderError(
                "OPENAI_COMPATIBLE_API_KEY is missing or still uses the placeholder value"
            )
        if self._client is None:
            try:
                from openai import OpenAI
            except ImportError as exc:  # pragma: no cover - covered in deployment environment.
                raise ProviderError("Install the `openai` package to use the SiliconFlow provider") from exc
            self._client = OpenAI(
                api_key=self.settings.api_key,
                base_url=self.settings.base_url,
                timeout=self.settings.request_timeout,
                max_retries=0,
            )
        return self._client

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
        json_mode: bool = False,
        enable_thinking: bool | None = None,
        attempt_hook: Callable[[], None] | None = None,
    ) -> ProviderResponse:
        if self.settings.remote_calls_disabled:
            raise ProviderError("Offline mode: remote generation is disabled")
        prompt_hash = _prompt_hash(messages)
        request: dict[str, Any] = {
            "model": self.settings.chat_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "extra_body": {
                "enable_thinking": (
                    self.settings.agent_enable_thinking
                    if enable_thinking is None
                    else enable_thinking
                )
            },
        }
        if json_mode:
            request["response_format"] = {"type": "json_object"}

        last_error: Exception | None = None
        for attempt in range(self.settings.max_retries + 1):
            if attempt_hook:
                attempt_hook()
            started = time.perf_counter_ns()
            try:
                response = self.client.chat.completions.create(**request)
                content = response.choices[0].message.content or ""
                usage = _usage_dict(getattr(response, "usage", None))
                return ProviderResponse(
                    text=content,
                    prompt_hash=prompt_hash,
                    latency_ms=(time.perf_counter_ns() - started) / 1_000_000,
                    usage=usage,
                    model=str(getattr(response, "model", self.settings.chat_model)),
                    finish_reason=getattr(response.choices[0], "finish_reason", None),
                )
            except Exception as exc:  # provider SDK types vary by version.
                last_error = exc
                if attempt >= self.settings.max_retries or not _retryable(exc):
                    break
                time.sleep(min(2**attempt, 8))
        raise ProviderError(_safe_error_message(last_error)) from last_error

    def chat_json(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
    ) -> tuple[dict[str, Any], ProviderResponse]:
        response = self.chat(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=True,
        )
        try:
            return _parse_json(response.text), response
        except (ValueError, json.JSONDecodeError):
            repair_messages = [
                {
                    "role": "system",
                    "content": "Return only one valid JSON object. Do not add Markdown fences or explanations.",
                },
                {
                    "role": "user",
                    "content": f"Repair this model output into valid JSON without changing its meaning:\n{response.text}",
                },
            ]
            repaired = self.chat(
                repair_messages,
                temperature=0.0,
                max_tokens=max_tokens,
                json_mode=True,
            )
            return _parse_json(repaired.text), ProviderResponse(
                text=repaired.text,
                prompt_hash=response.prompt_hash,
                latency_ms=response.latency_ms + repaired.latency_ms,
                usage=_merge_usage(response.usage, repaired.usage),
                model=repaired.model or response.model,
            )

    def embed(self, texts: list[str]) -> EmbeddingResponse:
        if self.settings.remote_calls_disabled:
            raise ProviderError("Offline mode: remote embeddings are disabled")
        cleaned = [text.strip() for text in texts]
        if not cleaned or any(not text for text in cleaned):
            raise ProviderError("Embedding input must contain non-empty text")
        request: dict[str, Any] = {
            "model": self.settings.embedding_model,
            "input": cleaned,
            "encoding_format": "float",
        }
        if self.settings.embedding_dimensions:
            request["dimensions"] = self.settings.embedding_dimensions
        last_error: Exception | None = None
        for attempt in range(self.settings.max_retries + 1):
            started = time.perf_counter_ns()
            try:
                response = self.client.embeddings.create(**request)
                rows = sorted(response.data, key=lambda item: int(getattr(item, "index", 0)))
                vectors = [list(map(float, item.embedding)) for item in rows]
                if len(vectors) != len(cleaned) or any(not vector for vector in vectors):
                    raise ProviderError("Embedding provider returned an unexpected vector count")
                return EmbeddingResponse(
                    vectors=vectors,
                    latency_ms=(time.perf_counter_ns() - started) / 1_000_000,
                    usage=_usage_dict(getattr(response, "usage", None)),
                    model=str(getattr(response, "model", self.settings.embedding_model)),
                )
            except Exception as exc:  # provider SDK types vary by version.
                last_error = exc
                if attempt >= self.settings.max_retries or not _retryable(exc):
                    break
                time.sleep(min(2**attempt, 8))
        raise ProviderError(_safe_embedding_error_message(last_error)) from last_error


# Backward-compatible import for callers of the original DeepSeek-named adapter.
DeepSeekProvider = SiliconFlowProvider


def _parse_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
    payload = json.loads(cleaned.strip())
    if not isinstance(payload, dict):
        raise ValueError("Model JSON output must be an object")
    return payload


def _prompt_hash(messages: list[dict[str, str]]) -> str:
    payload = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _usage_dict(usage: Any) -> dict[str, int]:
    if usage is None:
        return {}
    result: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = getattr(usage, key, None)
        if isinstance(value, int):
            result[key] = value
    return result


def _merge_usage(first: dict[str, int], second: dict[str, int]) -> dict[str, int]:
    return {key: first.get(key, 0) + second.get(key, 0) for key in set(first) | set(second)}


def _retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status in {408, 409, 429} or (isinstance(status, int) and status >= 500):
        return True
    name = exc.__class__.__name__.lower()
    return any(token in name for token in ("timeout", "connection", "rate"))


def _safe_error_message(exc: Exception | None) -> str:
    if exc is None:
        return "Unknown provider error"
    status = getattr(exc, "status_code", None)
    if status:
        return f"SiliconFlow provider request failed (status={status}, type={exc.__class__.__name__})"
    return f"SiliconFlow provider request failed (type={exc.__class__.__name__})"


def _safe_embedding_error_message(exc: Exception | None) -> str:
    if exc is None:
        return "Unknown embedding provider error"
    status = getattr(exc, "status_code", None)
    if status:
        return f"Embedding provider request failed (status={status}, type={exc.__class__.__name__})"
    return f"Embedding provider request failed (type={exc.__class__.__name__})"
