import copy
import json
from pathlib import Path
from agent_runtime.v2.editorial_evaluation import read_cases, public_payload, grade

FIXTURES = Path(__file__).parents[1]/'evaluation/fixtures/v2_story_consistency.jsonl'


def test_case_pairs_have_disjoint_holdout_and_unique_current_evidence():
    cases=read_cases(FIXTURES)
    assert len(cases)==16 and sum(c['judge_only']['expected_problem'] for c in cases)==8
    dev={c['pair'] for c in cases if c['split']=='development'}
    hold={c['pair'] for c in cases if c['split']=='holdout'}
    assert len(dev)==len(hold)==4 and not dev & hold


def test_private_expected_answers_never_enter_provider_payload():
    cases=read_cases(FIXTURES)
    for c in cases:c['judge_only']['rationale']='PRIVATE_EXPECTED_SENTINEL'
    text=json.dumps(public_payload(cases),ensure_ascii=False)
    assert 'PRIVATE_EXPECTED_SENTINEL' not in text and 'judge_only' not in text
    assert not any(c['id'] in text for c in cases)


def test_mock_never_claims_semantic_accuracy_and_missing_cases_are_errors():
    cases=read_cases(FIXTURES)
    data=dict(case_reviews=[dict(case_id=f'c{n:02d}',issues=[]) for n in range(len(cases))])
    report=grade(cases,data)
    assert report['overall']['detection_rate'] is None and report['overall']['false_positive_rate'] is None
    assert grade(cases,{})['overall']['errors']==16


def test_raw_false_alert_and_unsupported_auto_repair_are_separate_metrics():
    case=next(c for c in read_cases(FIXTURES) if not c['judge_only']['expected_problem'])
    case=copy.deepcopy(case)
    issue=dict(chapter=1,quote=case['input']['chapters'][0]['text'],category='语言',
        defect_type='preference',certainty='clear',protected=False,reason='略显生硬',related_evidence=None)
    report=grade([case],dict(case_reviews=[dict(case_id='c00',issues=[issue])]),live=True)
    assert report['overall']['false_positive_rate']==1
    assert report['overall']['normal_auto_repair_rate']==0


def test_wrong_quote_does_not_count_as_expected_evidence_hit():
    case=next(c for c in read_cases(FIXTURES) if c['judge_only']['expected_problem'])
    issue=dict(chapter=1,quote='不存在的原文',category=case['judge_only']['category'],
        defect_type='contradiction',certainty='clear',reason='需要核对',related_evidence=[])
    report=grade([case],dict(case_reviews=[dict(case_id='c00',issues=[issue])]),live=True)
    assert report['overall']['detection_rate']==1 and report['overall']['expected_evidence_hit_rate']==0
