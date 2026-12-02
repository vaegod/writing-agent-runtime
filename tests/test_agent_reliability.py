import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from agent_runtime import memory
from agent_runtime.config import load_settings
from agent_runtime.provider import ProviderResponse
from agent_runtime.service import AgentError, AgentService
from agent_runtime.skills import SkillRegistry
from test_agent_runtime import FakeProvider, FakeTools


def make_service(tmp_path, provider=None):
    root = Path(__file__).resolve().parents[1]
    settings = replace(load_settings(root), workspace_root=tmp_path, story_root=tmp_path / 'stories',
                       memory_index_dir=tmp_path / 'index', api_key='fake', memory_background_index=False, writing_quality_checks=False)
    return AgentService(settings, provider=provider or FakeProvider(),
                        registry=SkillRegistry(root / 'skills'), tools=FakeTools())


def to_review(service):
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise='A writer recovers stolen work')
    for _ in range(4):
        state = service.advance(state.run_id)
    service.approve(state.run_id, checkpoint='outline', decision='approve')
    for _ in range(2):
        state = service.advance(state.run_id)
    return state


class RevisionProvider(FakeProvider):
    def __init__(self, always_fail=False, invalid_edit=False):
        super().__init__()
        self.reviews = 0
        self.revisions = 0
        self.always_fail = always_fail
        self.invalid_edit = invalid_edit

    def chat(self, messages, **kwargs):
        text = messages[-1]['content']
        if '<REVISION_MODE>' in text:
            self.revisions += 1
            payload = {'edits': [{'section_number': 99 if self.invalid_edit else 1,
                                 'content': f'The original evidence was recovered in revision {self.revisions}.'}]}
        elif '<PHASE>review</PHASE>' in text:
            self.reviews += 1
            from agent_runtime.story_state import body_sections
            passed = self.reviews > 1 and not self.always_fail
            quote = body_sections(text.split('BODY:\n', 1)[1].split('</INSTRUCTION>', 1)[0])[1]
            payload = {'passed': passed,
                       'summary': 'Check causality', 'issues': [] if passed else [{
                           'category': 'causality', 'severity': 'must_fix', 'section_number': 1,
                           'quote': quote, 'reason': 'Missing evidence for the action',
                           'fix': 'Repair section one', 'related_evidence': []}],
                       'revision_plan': ['Repair section one']}
        else:
            return super().chat(messages, **kwargs)
        return ProviderResponse(json.dumps(payload), 'test', 1.0, {}, 'fake')


def test_missing_faiss_falls_back_and_run_can_advance(tmp_path, monkeypatch):
    def unavailable():
        raise memory.SemanticMemoryError('not installed')
    monkeypatch.setattr(memory, '_load_faiss', unavailable)
    service = make_service(tmp_path)
    assert memory._faiss_available() is False
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise='test')
    state = service.advance(state.run_id)
    assert state.phase == 'package'


def test_index_build_does_not_block_retrieval(tmp_path):
    service = make_service(tmp_path)
    ready, release = threading.Event(), threading.Event()
    def building():
        with service.semantic_memory._lock:
            ready.set()
            release.wait(5)
    thread = threading.Thread(target=building)
    thread.start()
    try:
        assert ready.wait(2)
        hits, info = service.semantic_memory.search('test', service.provider.embed)
        assert hits == [] and info['indexing']
    finally:
        release.set()
        thread.join(2)


def test_failed_review_revises_and_preserves_unchanged_sections(tmp_path):
    provider = RevisionProvider()
    service = make_service(tmp_path, provider)
    state = to_review(service)
    original = service._artifact_text(state, 'body')
    state = service.advance(state.run_id)
    assert state.phase == 'review' and state.status == 'created'
    state = service.advance(state.run_id)
    assert state.phase == 'submission' and state.status == 'waiting_approval'
    revised = service._artifact_text(state, 'body')
    assert original.split('2\n')[1] == revised.split('2\n')[1]
    assert provider.revisions == 1
    backup = Path(state.project_dir) / state.input['body_versions'][0]['before']
    assert backup.read_text(encoding='utf-8') == original


def test_revision_budget_stops_before_approval(tmp_path):
    service = make_service(tmp_path, RevisionProvider(always_fail=True))
    state = to_review(service)
    service.advance(state.run_id)
    service.advance(state.run_id)
    with pytest.raises(AgentError, match='two revisions'):
        service.advance(state.run_id)
    state = service.get_state(state.run_id)
    assert state.status == 'blocked' and state.phase == 'review'
    assert state.input['review_revision_count'] == 2
    assert not any(c['name'] == 'final_submission' for c in state.checkpoints)


def test_invalid_revision_preserves_original(tmp_path):
    service = make_service(tmp_path, RevisionProvider(invalid_edit=True))
    state = to_review(service)
    original = service._artifact_text(state, 'body')
    service.advance(state.run_id)
    with pytest.raises(AgentError, match='unknown or duplicate'):
        service.advance(state.run_id)
    assert service._artifact_text(service.get_state(state.run_id), 'body') == original


def test_final_human_revision_changes_body(tmp_path):
    provider = RevisionProvider()
    provider.reviews = 1
    service = make_service(tmp_path, provider)
    state = to_review(service)
    state = service.advance(state.run_id)
    service.approve(state.run_id, checkpoint='final_submission', decision='revise', feedback='Repair evidence')
    state = service.advance(state.run_id)
    assert provider.revisions == 1 and state.status == 'waiting_approval'


def test_fact_correction_removes_old_value_and_keeps_audit(tmp_path):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise='test')
    state.working_memory['confirmed_facts'] = ['Alice is a doctor']
    service._update_working_memory(state, phase='setting', user_message='Change Alice to a lawyer',
                                  assistant_reply='Updated', memory_update={
                                      'remove': {'confirmed_facts': ['Alice is a doctor']},
                                      'confirmed_facts': ['Alice is a lawyer']})
    assert state.working_memory['confirmed_facts'] == ['Alice is a lawyer']
    assert state.working_memory['history'][0]['value'] == 'Alice is a doctor'


def test_crash_after_body_write_recovers_without_model_call(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise='test')
    for _ in range(4):
        service.advance(state.run_id)
    service.approve(state.run_id, checkpoint='outline', decision='approve')
    append = service._append_body_section
    def crash(*args):
        append(*args)
        raise OSError('simulated crash after write')
    monkeypatch.setattr(service, '_append_body_section', crash)
    with pytest.raises(AgentError):
        service.advance(state.run_id)
    calls = len(service.provider.calls)
    monkeypatch.setattr(service, '_append_body_section', append)
    state = service.advance(state.run_id, feedback='retry')
    assert len(service.provider.calls) == calls
    assert state.draft['next_section'] == 2
    assert service._artifact_text(state, 'body').count('1\n') == 1


def test_review_tool_retry_does_not_skip_checkpoint(tmp_path):
    from agent_runtime.tools import ToolResult
    service = make_service(tmp_path)
    state = to_review(service)
    class Once(FakeTools):
        fail = True
        def run(self, name, **kwargs):
            if name == 'duplicate_scan' and self.fail:
                self.fail = False
                return ToolResult(name, False, 1, '', 'temporary failure', None)
            return super().run(name, **kwargs)
    service.tools = Once()
    with pytest.raises(AgentError):
        service.advance(state.run_id)
    state = service.advance(state.run_id, feedback='retry')
    assert state.status == 'waiting_approval'
    assert state.checkpoints[-1]['name'] == 'final_submission'
    assert state.input['review']['passed'] is True

def test_interrupted_revision_commits_without_second_generation(tmp_path, monkeypatch):
    provider = RevisionProvider()
    service = make_service(tmp_path, provider)
    state = to_review(service)
    service.advance(state.run_id)
    commit = service._commit_revision
    def crash(*args):
        raise OSError('simulated interruption before commit')
    monkeypatch.setattr(service, '_commit_revision', crash)
    with pytest.raises(AgentError):
        service.advance(state.run_id)
    assert provider.revisions == 1
    monkeypatch.setattr(service, '_commit_revision', commit)
    state = service.advance(state.run_id, feedback='retry')
    assert provider.revisions == 1 and state.status == 'waiting_approval'


def test_concurrent_mutations_are_serialized(tmp_path):
    import time
    from concurrent.futures import ThreadPoolExecutor
    class SlowProvider(FakeProvider):
        active = 0
        overlap = False
        guard = threading.Lock()
        def chat(self, *args, **kwargs):
            with self.guard:
                self.active += 1
                self.overlap |= self.active > 1
            try:
                time.sleep(.04)
                return super().chat(*args, **kwargs)
            finally:
                with self.guard:
                    self.active -= 1
    provider = SlowProvider()
    service = make_service(tmp_path, provider)
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise='test')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda text: service.chat(state.run_id, text), ['first idea', 'second idea']))
    assert not provider.overlap
    state = service.get_state(state.run_id)
    assert len(state.conversations['topic']) == 4
    assert state.model['response_count'] == 2


def test_real_package_tool_uses_active_setting_version(tmp_path):
    import shutil
    from agent_runtime.tools import ToolRegistry
    root = Path(__file__).resolve().parents[1]
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    shutil.copy2(root / 'scripts' / 'build-submission-package.ps1', scripts)
    service = make_service(tmp_path)
    service.tools = ToolRegistry(service.settings)
    state = service.create_run(workflow_mode="advanced", explore_topics=True, premise='test')
    project = Path(state.project_dir)
    (project / '设定.md').write_text('obsolete invalid setting', encoding='utf-8')
    setting = '# 设定\n\n- 干净投稿标题：新的标题\n\n### 主导语\n' + '这是导语。' * 35 + '\n\n## 故事设定\n设定。'
    (project / 'setting_v2.md').write_text(setting, encoding='utf-8')
    (project / '正文.md').write_text('1\n这是正文。\n', encoding='utf-8')
    state.artifacts['setting'] = 'setting_v2.md'
    _, store = service.repository.find(state.run_id)
    store.save(state)
    result = service._run_tool(state, store, 'build_submission_package', 'submission')
    assert result.ok, result.stderr
    assert '新的标题' in (project / '投稿包.md').read_text(encoding='utf-8')
