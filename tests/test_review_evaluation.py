import json
from pathlib import Path

import pytest

from agent_runtime.review_evaluation import read_cases, grade_case, summarize, run_cases
from agent_runtime.review_prompt import build_review_instruction


FIXTURES = Path(__file__).resolve().parents[1] / 'evaluation/fixtures/review_reliability_v1.jsonl'


def sample_result(case, payload, mode='live'):
    return {'id': case['id'], 'split': case['split'], 'expected_problem': case['judge_only']['expected_problem'],
            'grade': grade_case(case, payload, mode=mode), 'usage': {'prompt_tokens': 100, 'total_tokens': 150},
            'call_count': 1}


def test_frozen_set_has_ten_pairs_and_pair_disjoint_holdout():
    rows = read_cases(FIXTURES)
    assert len(rows) == 20 and len({r['pair'] for r in rows}) == 10
    assert sum(r['judge_only']['expected_problem'] for r in rows) == 10
    dev = {r['pair'] for r in rows if r['split'] == 'development'}
    holdout = {r['pair'] for r in rows if r['split'] == 'holdout'}
    assert len(dev) == 6 and len(holdout) == 4 and not dev.intersection(holdout)


def test_false_positive_and_guard_are_separate_metrics():
    case = read_cases(FIXTURES)[0]
    payload = {'passed': False, 'issues': ['unsupported opinion'], 'revision_plan': ['rewrite']}
    row = sample_result(case, payload)
    summary = summarize([row], mode='live')['overall']
    assert summary['false_positive_rate'] == 1
    assert summary['manual_or_error_rate'] == 1
    assert summary['normal_auto_revision_rate'] == 0


def test_wrong_finding_is_not_expected_evidence_hit():
    case = read_cases(FIXTURES)[1]
    first = case['input']['body'].split('2\n')[0].split('1\n')[1].strip()
    payload = {'passed': False, 'issues': [{'category': 'ownership', 'severity': 'must_fix',
        'section_number': 1, 'quote': first, 'reason': 'spurious criticism of handing over', 'fix': 'remove handoff'}],
        'revision_plan': []}
    grade = grade_case(case, payload, mode='live')
    assert grade['model_alert'] and not grade['reference_evidence_hit']
    quote = case['judge_only']['evidence'][0]['quote']
    payload['issues'][0].update(section_number=2, quote=quote)
    assert grade_case(case, payload, mode='live')['reference_evidence_hit']


def test_schema_failure_stays_visible_and_mock_never_claims_accuracy():
    case = read_cases(FIXTURES)[0]
    row = sample_result(case, {'passed': 'yes', 'issues': [], 'revision_plan': []})
    summary = summarize([row], mode='live')['overall']
    assert summary['errors'] == 1 and summary['valid_responses'] == 0
    assert summary['false_positive_rate'] is None
    row = sample_result(case, {'passed': True, 'issues': [], 'revision_plan': []}, mode='mock')
    summary = summarize([row], mode='mock')['overall']
    assert summary['false_positives'] is None and summary['detection_rate'] is None


def test_mock_harness_does_not_send_private_reference_and_freezes_outputs(tmp_path):
    cases = read_cases(FIXTURES)[:2]
    for case in cases:
        case['judge_only']['rationale'] = 'PRIVATE_REFERENCE_SENTINEL'
    path = tmp_path / 'cases.jsonl'
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in cases), encoding='utf-8')
    output = tmp_path / 'run'
    summary = run_cases(path, output, max_calls=2)
    assert summary['mode'] == 'mock' and summary['overall']['false_positive_rate'] is None
    for file in output.glob('*/prompts.jsonl'):
        content = file.read_text(encoding='utf-8')
        assert 'PRIVATE_REFERENCE_SENTINEL' not in content and 'judge_only' not in content
    manifest = json.loads((output / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['embedding_calls'] == 0 and manifest['sdk_retries'] == 0
    with pytest.raises(FileExistsError):
        run_cases(path, output, max_calls=2)
    with pytest.raises(ValueError, match='cap'):
        run_cases(path, tmp_path / 'over_budget', max_calls=1)


def test_wrong_reference_quote_and_broken_pair_are_rejected(tmp_path):
    cases = read_cases(FIXTURES)[:2]
    path = tmp_path / 'broken.jsonl'
    cases[1]['judge_only']['evidence'][0]['quote'] = 'not in body'
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in cases), encoding='utf-8')
    with pytest.raises(ValueError, match='evidence'):
        read_cases(path)
    path.write_text(json.dumps(cases[0]), encoding='utf-8')
    with pytest.raises(ValueError, match='pair'):
        read_cases(path)


def test_production_prompt_limits_partial_ending_checks_and_keeps_actual_body():
    body = read_cases(FIXTURES)[8]['input']['body']
    prompt = build_review_instruction(body, partial=True, title_lead='UNRELATED_CARD')
    assert body in prompt and 'UNRELATED_CARD' not in prompt and 'PARTIAL DRAFT RECHECK' in prompt


def test_rejected_semantic_candidate_was_reverted_to_original_profile():
    import importlib.util
    # The original shared prompt is independently frozen with the evaluation run.
    snapshot = Path(__file__).resolve().parents[1] / 'evaluation/runs/review_reliability_before_20261002/source/review_prompt.py'
    if not snapshot.exists():
        pytest.skip('Frozen paid experiment snapshot is optional in an exported checkout')
    spec = importlib.util.spec_from_file_location('agent_runtime._original_prompt_test', snapshot)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for partial in (True, False):
        body = read_cases(FIXTURES)[0]['input']['body']
        assert build_review_instruction(body, partial=partial) == module.build_review_instruction(body, partial=partial)


def test_policy_replay_keeps_model_semantic_misses():
    case = next(r for r in read_cases(FIXTURES) if r['id'] == 'kinship_contradiction')
    payload = {'passed': True, 'issues': [], 'revision_plan': []}
    grade = grade_case(case, payload, mode='live')
    assert grade['model_alert'] is False and grade['label_correct'] is False
    assert grade['reference_evidence_hit'] is False  # Citation adapter cannot invent a missed finding.


def test_failed_json_is_journaled_without_an_extra_model_call(tmp_path, monkeypatch):
    from agent_runtime.review_evaluation import PlumbingProvider
    from agent_runtime.provider import ProviderResponse
    def broken(self, messages, **kwargs):
        return ProviderResponse('not valid json', 'broken', 1, {'total_tokens': 10}, 'mock')
    monkeypatch.setattr(PlumbingProvider, 'chat', broken)
    cases = read_cases(FIXTURES)[:2]
    path = tmp_path / 'cases.jsonl'
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in cases), encoding='utf-8')
    output = tmp_path / 'broken_run'
    summary = run_cases(path, output, max_calls=2)
    assert summary['overall']['errors'] == 2 and summary['overall']['total_calls'] == 2
    for case in cases:
        records = json.loads((output / case['id'] / 'calls.json').read_text(encoding='utf-8'))
        assert len(records) == 1 and records[0]['response_text'] == 'not valid json'
