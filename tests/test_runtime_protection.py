import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from agent_runtime.service import AgentError
from agent_runtime.state import StateConflictError
from agent_runtime.provider import ProviderResponse
from test_agent_reliability import make_service
from test_agent_runtime import FakeProvider


def test_stale_state_save_cannot_overwrite_newer_state(tmp_path):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", premise="test")
    old, store = service.repository.find(state.run_id)
    newer = store.load()
    newer.input["latest"] = "preserve"
    store.save(newer)
    old.input["latest"] = "lost"
    with pytest.raises(StateConflictError):
        store.save(old)
    assert store.load().input["latest"] == "preserve"


class BlockingProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.started, self.release = threading.Event(), threading.Event()

    def chat(self, *args, **kwargs):
        self.started.set()
        assert self.release.wait(5)
        return super().chat(*args, **kwargs)


def test_cancel_does_not_wait_and_late_output_is_discarded(tmp_path):
    provider = BlockingProvider()
    service = make_service(tmp_path, provider)
    state = service.create_run(workflow_mode="advanced", premise="test")
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.advance, state.run_id)
        try:
            assert provider.started.wait(2)
            started = time.monotonic()
            cancelled = service.cancel(state.run_id)
            assert time.monotonic() - started < .5
            assert cancelled.status == "cancelling"
        finally:
            provider.release.set()
        with pytest.raises(AgentError, match="Cancellation"):
            future.result(timeout=2)
    state = service.get_state(state.run_id)
    assert state.status == "cancelled"
    assert "title_lead" not in state.artifacts
    assert state.model["budget"]["attempts"] == 1


def test_separate_service_instance_cannot_mutate_busy_run(tmp_path):
    provider = BlockingProvider()
    first = make_service(tmp_path, provider)
    second = make_service(tmp_path)
    state = first.create_run(workflow_mode="advanced", premise="test")
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first.advance, state.run_id)
        try:
            assert provider.started.wait(2)
            with pytest.raises(AgentError, match="another worker"):
                second.chat(state.run_id, "try to change it")
        finally:
            provider.release.set()
        future.result(timeout=2)
    assert not second.provider.calls


def test_budget_exhaustion_blocks_and_explicit_raise_can_resume(tmp_path):
    service = make_service(tmp_path)
    service.settings = replace(service.settings, run_max_calls=1)
    state = service.create_run(workflow_mode="advanced", premise="test")
    service.advance(state.run_id)
    with pytest.raises(AgentError, match="call budget"):
        service.advance(state.run_id)
    assert len(service.provider.calls) == 1
    service.set_budget(state.run_id, 2, 2000000)
    state = service.advance(state.run_id, feedback="继续")
    assert state.phase == "outline" and state.model["budget"]["attempts"] == 2


def test_token_reservation_can_stop_before_any_model_call(tmp_path):
    service = make_service(tmp_path)
    service.settings = replace(service.settings, run_max_tokens=1)
    state = service.create_run(workflow_mode="advanced", premise="test")
    with pytest.raises(AgentError, match="token budget"):
        service.advance(state.run_id)
    assert service.provider.calls == []


def test_unknown_usage_is_not_counted_as_free(tmp_path):
    class Unknown(FakeProvider):
        def chat(self, *args, **kwargs):
            response = super().chat(*args, **kwargs)
            return ProviderResponse(response.text, response.prompt_hash, response.latency_ms, {}, response.model)
    service = make_service(tmp_path, Unknown())
    state = service.advance(service.create_run(workflow_mode="advanced", premise="test").run_id)
    budget = state.model["budget"]
    assert budget["charged_tokens"] > 0 and budget["unknown_usage_attempts"] == 1


def test_old_proposal_is_rejected_after_another_proposal_is_adopted(tmp_path):
    from test_four_stages import FocusedProvider, partial_draft
    service = make_service(tmp_path, FocusedProvider())
    state = partial_draft(service)
    first = service.request_targeted_edit(state.run_id, "package", "first")
    second = service.request_targeted_edit(state.run_id, "package", "second")
    service.apply_chat_message(state.run_id, second["message"]["id"])
    with pytest.raises(AgentError, match="Story changed"):
        service.apply_chat_message(state.run_id, first["message"]["id"])


def test_repeated_adoption_remains_idempotent_after_stage_changes(tmp_path):
    from test_four_stages import FocusedProvider, partial_draft
    service = make_service(tmp_path, FocusedProvider())
    state = partial_draft(service)
    response = service.request_targeted_edit(state.run_id, "package", "title")
    service.apply_chat_message(state.run_id, response["message"]["id"])
    service.advance_stage(state.run_id)
    repeated = service.apply_chat_message(state.run_id, response["message"]["id"])
    assert repeated["already_applied"]


def test_expected_revision_rejects_an_outdated_client(tmp_path):
    from test_four_stages import FocusedProvider, partial_draft
    service = make_service(tmp_path, FocusedProvider())
    state = partial_draft(service)
    response = service.request_targeted_edit(state.run_id, "package", "title")
    with pytest.raises(AgentError, match="version changed"):
        service.apply_chat_message(state.run_id, response["message"]["id"], expected_revision=state.revision)


def test_native_retry_is_charged_and_cannot_exceed_call_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent_runtime.provider import SiliconFlowProvider
    import agent_runtime.provider as provider_module
    service = make_service(tmp_path)
    service.settings = replace(service.settings, run_max_calls=1, max_retries=2, offline=False)
    provider = SiliconFlowProvider(service.settings)
    calls = []
    def timeout(**kwargs):
        calls.append(kwargs)
        raise TimeoutError("simulated")
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=timeout)))
    service.provider = provider
    monkeypatch.setattr(provider_module.time, "sleep", lambda seconds: None)
    state = service.create_run(workflow_mode="advanced", premise="test")
    with pytest.raises(AgentError, match="call budget"):
        service.advance(state.run_id)
    assert len(calls) == 1
    assert service.get_state(state.run_id).model["budget"]["unknown_usage_attempts"] == 1


def test_operation_lock_is_shared_with_another_python_process(tmp_path):
    import subprocess
    import sys
    from agent_runtime.locking import file_lock
    lock = tmp_path / "operation.lock"
    script = "from pathlib import Path; import sys; from agent_runtime.locking import file_lock, RunBusyError\ntry:\n with file_lock(Path(sys.argv[1])): sys.exit(2)\nexcept RunBusyError: print('busy')"
    with file_lock(lock):
        result = subprocess.run([sys.executable, "-c", script, str(lock)], capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and "busy" in result.stdout
