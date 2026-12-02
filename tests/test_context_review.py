import json
from pathlib import Path

import pytest

from agent_runtime.review_evidence import audit_review, normalize_related_evidence
from agent_runtime.skills import SkillRegistry
from agent_runtime.provider import ProviderResponse
from test_agent_reliability import make_service, to_review
from test_agent_runtime import FakeProvider


BODY = '1\n我把唯一的钥匙交给陆禾。\n2\n钥匙仍在陆禾手里，我却拿它打开了门。\n'


def issue(**changes):
    result = {'category': 'ownership', 'severity': 'must_fix', 'section_number': 2,
              'quote': '钥匙仍在陆禾手里，我却拿它打开了门。', 'reason': '钥匙没有交还却被我使用',
              'fix': '补上合理交接或保留等待',
              'related_evidence': [{'section_number': 1, 'quote': '我把唯一的钥匙交给陆禾。'}]}
    result.update(changes)
    return result


@pytest.mark.parametrize('changes', [
    {'quote': '不存在的正文证据'}, {'section_number': 1}, {'section_number': True},
    {'category': 'length'}, {'category': 'formatting'}, {'fix': ''},
    {'related_evidence': [{'section_number': 1, 'quote': '编造的早期状态'}]},
])
def test_unsupported_findings_never_trigger_rewrite(changes):
    audit = audit_review({'passed': False, 'issues': [issue(**changes)]}, BODY)
    assert audit['decision'] == 'manual_review' and audit['rejected'] and not audit['accepted']


def test_grounded_contradiction_is_actionable_even_with_inconsistent_pass_flag():
    audit = audit_review({'passed': True, 'issues': [issue()]}, BODY)
    assert audit['decision'] == 'revise' and audit['model_passed'] is True


def test_cited_objections_after_author_scoped_edit_require_author_decision():
    audit = audit_review({'passed': False, 'issues': [issue()]}, BODY, partial=True)
    assert audit['decision'] == 'manual_review' and audit['author_scope_guard']
    assert len(audit['accepted']) == 1  # Cited issue remains visible; it is not erased.


def test_style_and_uncertainty_are_not_auto_revision_commands():
    for severity in ('optional', 'uncertain', 'keep'):
        audit = audit_review({'passed': True, 'issues': [issue(severity=severity)]}, BODY)
        assert audit['decision'] == 'pass' and len(audit['warnings']) == 1
    assert audit_review({'passed': False, 'issues': ['legacy opinion']}, BODY)['decision'] == 'manual_review'
    assert audit_review({'passed': False, 'issues': [issue(category='payoff')]}, BODY, partial=True)['decision'] == 'manual_review'


def test_skill_profiles_keep_genre_without_full_core_or_submission_guide():
    root = Path(__file__).resolve().parents[1]
    registry = SkillRegistry(root / 'skills', max_chars=12000)
    for phase in ('setting', 'outline', 'draft', 'review'):
        names = registry.skills_for_phase(phase, premise='专业悬疑故事')
        text = registry.render_bundle(names, phase=phase, include_submission_guide=True)
        assert ('story-fanqie-compliance' if phase == 'review' else 'fanqie-hit-short-story') in text
        assert '本机规则.md' in text
        assert 'fanqie-short-story-core/SKILL.md' not in text.replace('\\', '/')
        assert 'TRUSTED SUBMISSION GUIDE' not in text
        assert len(text) <= (8000 if phase == 'review' else 12000)


def test_review_packet_is_isolated_from_reference_and_stale_plan(tmp_path, monkeypatch):
    provider = FakeProvider()
    service = make_service(tmp_path, provider)
    state = to_review(service)
    _, store = service.repository.find(state.run_id)
    state.input.update(review={'summary': 'STALE_REVIEW_OPINION'},
                       pending_revision_edits={'bad': 'CACHED_PROPOSAL'}, knowledge_gates=[{'literal': '秘密', 'not_before_section': 2}],
                       last_feedback='作者最新要求')
    state.working_memory['summary'] = 'OLD_AGENT_SUMMARY'
    state.working_memory['user_preferences'] = ['保留第一人称']
    store.save(state)
    def forbidden(*args, **kwargs):
        raise AssertionError('review must not retrieve reference stories')
    monkeypatch.setattr(service, '_retrieve_memory', forbidden)
    state = service.advance(state.run_id)
    user = provider.calls[-1][-1]['content']
    system = provider.calls[-1][0]['content']
    assert 'creation-prompt.md' not in system and 'task-preflight.md' not in system
    assert 'FACT OUTPUT RULES' not in system
    assert 'STALE_REVIEW_OPINION' not in user and 'CACHED_PROPOSAL' not in user
    assert '[outline]' not in user and 'OLD_AGENT_SUMMARY' not in user
    assert '作者最新要求' in user and '保留第一人称' in user and 'knowledge_gates' in user
    assert state.model['prompt_contexts'][-1]['total_chars'] == sum(len(m['content']) for m in provider.calls[-1])


def test_unverifiable_review_blocks_without_rewriting_and_remains_reviewable(tmp_path):
    class Ungrounded(FakeProvider):
        def chat(self, messages, **kwargs):
            if '<PHASE>review</PHASE>' in messages[-1]['content']:
                self.calls.append(messages)
                return ProviderResponse(json.dumps({'passed': False, 'summary': '长度不够',
                    'issues': ['假称字数不足'], 'revision_plan': ['重写全文']}), 'fake', 1, {}, 'fake')
            return super().chat(messages, **kwargs)
    provider = Ungrounded()
    service = make_service(tmp_path, provider)
    state = to_review(service)
    before = service._artifact_text(state, 'body')
    calls = len(provider.calls)
    state = service.advance_stage(state.run_id)
    assert state.status == 'blocked' and len(provider.calls) == calls + 1
    assert state.input['review']['passed'] is False
    assert state.input['review']['evidence_audit']['decision'] == 'manual_review'
    assert 'revision_requested' not in state.input
    assert service._artifact_text(state, 'body') == before
    state = service.decide_review(state.run_id, 'revise', '作者明确要求修改第一节')
    assert state.status == 'created' and state.input['revision_requested'] == '作者明确要求修改第一节'


def test_draft_context_contains_each_source_once_and_no_model_reports(tmp_path):
    provider = FakeProvider()
    service = make_service(tmp_path, provider)
    state = service.create_run(workflow_mode="advanced", premise='测试故事')
    for _ in range(3):
        state = service.advance(state.run_id)
    service.approve(state.run_id, checkpoint='outline', decision='approve')
    state = service.advance(state.run_id)
    state = service.advance(state.run_id)
    packet = provider.calls[-1][-1]['content']
    assert packet.count('林晚完成第1节行动。') == 1
    assert packet.count('主角用证据追回成果。') == 1
    assert packet.count('主角公开提交证据。') == 1


def test_citation_compatibility_validates_sources_without_mutating_model_output():
    import copy
    setting = '仓库只有一把钥匙，没有备用钥匙。'
    payload = {'passed': False, 'issues': [issue(related_evidence=[
        '1: 我把唯一的钥匙交给陆禾。', 'setting: 仓库只有一把钥匙，没有备用钥匙。'])]}
    original = copy.deepcopy(payload)
    audit = audit_review(payload, BODY, setting=setting)
    assert audit['decision'] == 'revise' and len(audit['normalizations']) == 2
    assert audit['accepted'][0]['related_evidence'][1] == {'source': 'setting', 'quote': setting}
    assert payload == original


@pytest.mark.parametrize('related', [
    ['2: 我把唯一的钥匙交给陆禾。'],
    ['setting: 不存在的作者规则'],
    [{'source': 'setting', 'section_number': 1, 'quote': '仓库只有一把钥匙。'}],
    [{'source': 'reference_only', 'quote': '我把唯一的钥匙交给陆禾。'}],
    ['OTHER_STORY_PATH: 我把唯一的钥匙交给陆禾。'],
    ['凭空猜测的辅助证据'],
])
def test_invalid_or_untrusted_auxiliary_sources_still_block(related):
    audit = audit_review({'passed': False, 'issues': [issue(related_evidence=related)]}, BODY,
                         setting='仓库只有一把钥匙。')
    assert audit['decision'] == 'manual_review' and audit['rejected'] and not audit['accepted']


def test_plain_auxiliary_quote_requires_unique_source():
    from agent_runtime.story_state import body_sections
    quote = '我把唯一的钥匙交给陆禾。'
    result, changes = normalize_related_evidence([quote], body_sections(BODY), '')
    assert result[0]['section_number'] == 1 and changes
    with pytest.raises(ValueError, match='unique'):
        normalize_related_evidence([quote], body_sections(BODY), quote)


def test_chapter_impact_profile_honors_explicit_length_request(tmp_path):
    from test_chapter_revision import ChapterProvider
    provider = ChapterProvider()
    service = make_service(tmp_path, provider)
    state = to_review(service)
    # Capture without executing a revision.
    original_chat = provider.chat
    captured = []
    def capture(messages, **kwargs):
        captured.append(messages)
        return original_chat(messages, **kwargs)
    provider.chat = capture
    service._json_stage(state, 'review', '<CHAPTER_CHECK>SECTION_NUMBER:1\nSECTION:\n林晚完成第1节行动。</CHAPTER_CHECK>',
                        contract={'affected': False, 'reason': 'string', 'evidence': 'string'}, compact=True)
    assert '包括明确要求的长度、设定和情节修改' in captured[0][0]['content']
    assert '<AUTHOR_CONSTRAINTS>' in captured[0][1]['content']
