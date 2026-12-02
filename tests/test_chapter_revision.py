import json
import re
from dataclasses import replace

import pytest

from agent_runtime.service import AgentError
from agent_runtime.provider import ProviderResponse
from test_agent_runtime import FakeProvider
from test_agent_reliability import make_service, to_review


class ChapterProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.reviews = 0
        self.fail_second_once = False
        self.checked = []
        self.rewritten = []

    def chat(self, messages, **kwargs):
        user = messages[-1]["content"]
        if "<CHAPTER_CHECK>" in user:
            number = int(re.search(r"SECTION_NUMBER:(\d+)", user).group(1))
            self.checked.append(number)
            if number == 2 and self.fail_second_once:
                self.fail_second_once = False
                raise OSError("simulated interruption")
            payload = {"affected": number == 1, "reason": "缺少文件依据" if number == 1 else "无需修改",
                       "evidence": "林晚完成第1节行动。" if number == 1 else ""}
        elif "<CHAPTER_REWRITE>" in user:
            number = int(re.search(r"SECTION_NUMBER:(\d+)", user).group(1))
            self.rewritten.append(number)
            payload = {"content": "林晚找回原始文件，完成第1节行动。", "story_delta": []}
        elif "<PHASE>review</PHASE>" in user:
            self.reviews += 1
            payload = {"passed": self.reviews > 1, "summary": "补充依据", "issues": [] if self.reviews > 1 else [{
                "category": "causality", "severity": "must_fix", "section_number": 1,
                "quote": "林晚完成第1节行动。", "reason": "缺少文件依据", "fix": "补充第一节行动依据"}],
                "revision_plan": []}
        else:
            return super().chat(messages, **kwargs)
        return ProviderResponse(json.dumps(payload, ensure_ascii=False), "chapter", 1, {"total_tokens": 10}, "fake")


def prepared(tmp_path):
    provider = ChapterProvider()
    service = make_service(tmp_path, provider)
    service.settings = replace(service.settings, chapter_revision_threshold=1)
    state = to_review(service)
    original = service._artifact_text(state, "body")
    service.advance(state.run_id)  # First review schedules a revision.
    return service, provider, state, original


def test_long_revision_checks_every_section_and_keeps_unaffected_text(tmp_path):
    service, provider, state, original = prepared(tmp_path)
    state = service.advance_stage(state.run_id)
    assert state.status == "waiting_approval"
    assert provider.checked == [1, 2] and provider.rewritten == [1]
    revised = service._artifact_text(state, "body")
    assert original.split("2\n")[1] == revised.split("2\n")[1]
    audit = json.loads(service._artifact_text(state, "revision_audit"))
    assert audit["preservation_pass"] and audit["changed_sections"] == [1]
    assert all(section["check"]["status"] == "checked" for section in audit["sections"])
    assert "找回原始文件" in service._artifact_text(state, "revision_diff")


def test_partial_queue_is_durable_and_does_not_publish_half_revised_story(tmp_path):
    service, provider, state, original = prepared(tmp_path)
    state = service.advance(state.run_id)
    assert state.input["revision_queue"]["cursor"] == 1
    assert service._artifact_text(state, "body") == original
    state = service.advance(state.run_id)
    assert "revision_queue" not in state.input
    assert provider.rewritten == [1]


def test_failed_second_check_reuses_first_saved_rewrite(tmp_path):
    service, provider, state, original = prepared(tmp_path)
    service.advance(state.run_id)
    provider.fail_second_once = True
    with pytest.raises(AgentError):
        service.advance(state.run_id)
    assert service._artifact_text(service.get_state(state.run_id), "body") == original
    state = service.advance(state.run_id, feedback="retry")
    assert state.status == "waiting_approval"
    assert provider.checked == [1, 2, 2] and provider.rewritten == [1]


def test_external_body_edit_blocks_queued_commit(tmp_path):
    service, provider, state, original = prepared(tmp_path)
    state = service.advance(state.run_id)
    body = service._artifact_path(state, "body")
    body.write_text(original.replace("第2节", "外部修改的第2节"), encoding="utf-8")
    with pytest.raises(AgentError, match="Body changed during"):
        service.advance(state.run_id)
    assert "外部修改" in body.read_text(encoding="utf-8")


def test_short_draft_with_long_target_uses_chapter_queue(tmp_path):
    service, provider, state, original = prepared(tmp_path)
    service.settings = replace(service.settings, chapter_revision_threshold=8000)
    state, store = service.repository.find(state.run_id)
    state.input["target_chars"] = 10000
    store.save(state)
    state = service.advance(state.run_id)
    assert state.input["revision_queue"]["cursor"] == 1
    assert service._artifact_text(state, "body") == original
