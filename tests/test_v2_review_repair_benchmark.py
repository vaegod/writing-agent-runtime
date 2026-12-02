import copy
import json
from pathlib import Path

import pytest

from agent_runtime.v2.benchmark_sources import parse_rows, select_pairs
from agent_runtime.v2.review_repair_evaluation import (
    chinese_cases, validate_cases, batch_payload, batch_grade, classify,
    metrics, repair_contract, seed_story, production_fingerprint, run_workflow, compatible_batch)
from test_v2_runtime import setup, fake

ROOT=Path(__file__).parents[1]


def cases():
    return chinese_cases(ROOT/'evaluation/fixtures/v2_review_repair.json')


def test_external_parser_drops_private_operation_and_rejects_bad_rows():
    data=parse_rows('23|||He left.|||He came back.|||SECRET_PERTURBATION\n')
    assert data['23']['text']=='He left. He came back.'
    with pytest.raises(ValueError):parse_rows('23|||invalid')
    with pytest.raises(ValueError):parse_rows('23|||a|||b|||x\n23|||a|||b|||x')


def test_external_pairing_joins_source_id_instead_of_row_order():
    positive=parse_rows('1|||One.|||Two.|||\n2|||Three.|||Four.|||\n')
    negative=parse_rows('2|||Three.|||Not four.|||negation\n1|||One.|||Not two.|||negation\n')
    selected=select_pairs(positive,negative,'consistency',2)
    assert len(selected)==4
    assert selected==select_pairs(positive,negative,'consistency',2)
    validate_cases(selected)
    for key in ('1','2'):
        rows=[c for c in selected if c['provenance']['source_id']==key]
        assert len(rows)==2 and rows[0]['input']!=rows[1]['input']


def test_private_labels_provenance_and_ids_never_enter_batch_payload():
    samples=cases()
    for c in samples:c['judge_only']['evidence'].append('SECRET_EXPECTED_ANSWER')
    text=json.dumps(batch_payload(samples),ensure_ascii=False)
    assert 'SECRET_EXPECTED_ANSWER' not in text and 'judge_only' not in text
    assert 'provenance' not in text and not any(c['id'] in text for c in samples)
    assert '12个' in text and '16个' not in text


def test_new_chinese_pairs_differ_from_legacy_debug_set():
    samples=cases()
    assert len(samples)==12 and sum(c['judge_only']['expected_problem'] for c in samples)==6
    old=(ROOT/'evaluation/fixtures/v2_story_consistency.jsonl').read_text(encoding='utf-8')
    assert all(c['input']['chapters'][0]['text'] not in old for c in samples)
    for c in samples:
        for phrase in c['judge_only']['repair']['preserve']:
            assert phrase in c['input']['chapters'][1]['text'] or not c['judge_only']['expected_problem']


@pytest.mark.parametrize('data',[{}, {'issues':[]}, {'issues':[{'case_id':'c00','issues':[]},{'case_id':'c00','issues':[]}]},
    {'issues':[{'case_id':'c00','issues':[{'quote':'fabricated'}]}]}])
def test_missing_duplicate_or_malformed_response_is_unknown_not_normal_pass(data):
    result,_=batch_grade([cases()[0]],data)
    assert not result[0]['schema_valid'] and result[0]['model_alert'] is None
    score=metrics(result)
    assert score['errors']==1 and score['false_positive_rate'] is None


def test_invented_evidence_still_counts_as_raw_alert_without_grounding():
    case=cases()[0]
    result=classify(case,[dict(chapter=1,quote='捏造的正文',category='因果',reason='矛盾',
        certainty='clear',defect_type='contradiction',protected=False,related_evidence=[])])
    assert result['model_alert'] and not result['grounded_alert']
    assert not result['automatic_repair_permitted']
    assert metrics([result])['false_positive_rate']==1


def test_mock_metrics_do_not_claim_semantic_rates():
    result=classify(cases()[1],[])
    score=metrics([result],live=False)
    assert score['publisher_or_synthetic_label_detection_rate'] is None
    assert score['target_evidence_location_rate'] is None


def test_actual_body_and_preservation_required_for_repair_success():
    case=cases()[1]
    before=copy.deepcopy(case['input'])
    after=copy.deepcopy(before)
    job=dict(status='candidate_ready')
    result=repair_contract(case,before,after,job)
    assert not result['objective_contract_met'] and not result['body_changed']
    after['chapters'][1]['text']=cases()[0]['input']['chapters'][1]['text']
    assert repair_contract(case,before,after,job)['objective_contract_met']
    after['chapters'][0]['text']='被擅自改写的前章'
    result=repair_contract(case,before,after,job)
    assert not result['objective_contract_met'] and not result['unrelated_chapters_preserved']


def test_deleting_error_without_required_events_is_not_success():
    case=cases()[1];before=copy.deepcopy(case['input']);after=copy.deepcopy(before)
    after['chapters'][1]['text']='我走了。'
    result=repair_contract(case,before,after,dict(status='candidate_ready'))
    assert result['forbidden_removed'] and not result['objective_contract_met']


def test_seed_story_is_only_in_supplied_isolated_store(tmp_path):
    from agent_runtime.v2.store import Store
    store=Store(tmp_path)
    book,revision=seed_story(store,cases()[1])
    assert book['candidate']==revision['id'] and book['accepted'] is None
    assert len(revision['chapters'])==2 and book['brief']['target_chars']<1000
    fingerprint=production_fingerprint(tmp_path)
    assert fingerprint==production_fingerprint(tmp_path)
    assert book['plan']['chapters'][1]['goal']=='保留本章原有事件，仅修正明确矛盾'


def test_downloaded_external_fixture_has_all_pairs_and_pinned_origin():
    path=ROOT/'evaluation/fixtures/openmeva_review.jsonl'
    if not path.exists():pytest.skip('公开数据尚未显式下载，测试不访问网络')
    rows=[json.loads(s) for s in path.read_text(encoding='utf-8').splitlines()]
    validate_cases(rows)
    assert len(rows)==80 and {r['language'] for r in rows}=={'en'}
    assert all(r['provenance']['dataset']=='Jiann/OpenMEVA' for r in rows)


def test_actual_workflow_keeps_normal_body_and_reports_noop_repair(setup):
    from agent_runtime.v2.gateway import Gateway, snapshot
    store,settings=setup
    gateway=Gateway(store,settings,fake)
    report=run_workflow(store,gateway,snapshot(store.root,gateway.defaults()),cases()[:2],live=False)
    assert report['overall']['review_read_only']
    assert report['overall']['false_positive_rate'] is None
    normal=next(r for r in report['results'] if not r['expected_problem'])
    problem=next(r for r in report['results'] if r['expected_problem'])
    assert 'repair' not in normal and normal['review_status']=='completed'
    assert not problem['repair']['objective_contract_met']
    assert not problem['repair']['body_changed']
    assert problem['repair']['system_status']=='revision_incomplete'
    assert all(b['accepted'] is None for b in store.all('books'))


def test_compatibility_probe_requires_complete_exact_ids():
    converted,changed=compatible_batch({'c01':{'issues':[]},'c00':{'issues':[]}},2)
    assert changed and converted=={'issues':[{'case_id':'c00','issues':[]},{'case_id':'c01','issues':[]}]}
    assert compatible_batch({'c00':{'issues':[]}},2)[1] is False
    assert compatible_batch({'c00':{'issues':[]},'unknown':{'issues':[]}},2)[1] is False
    assert compatible_batch({'c00':{'issues':[],'other':1}},1)[1] is False


def test_clock_error_is_not_fixed_by_deleting_weekday_or_adding_mystery():
    case=next(c for c in cases() if c['id']=='zh-midnight_order-1')
    before=copy.deepcopy(case['input']);after=copy.deepcopy(before)
    after['chapters'][1]['text']=after['chapters'][1]['text'].replace('那时仍是同一个星期五的晚上，','')
    assert not repair_contract(case,before,after,dict(status='candidate_ready'))['objective_contract_met']
    after['chapters'][1]['text']=after['chapters'][1]['text'].replace('凌晨一点。','凌晨一点，而手机日期仍停在星期五。')
    assert not repair_contract(case,before,after,dict(status='candidate_ready'))['objective_contract_met']


def test_patch_cannot_replay_an_already_present_protected_outcome():
    case=next(c for c in cases() if c['id']=='zh-one_use_rule-1')
    before=copy.deepcopy(case['input']);after=copy.deepcopy(before)
    normal=next(c for c in cases() if c['id']=='zh-one_use_rule-0')
    after['chapters'][1]['text']=normal['input']['chapters'][1]['text']+'弟弟随我进山，我们在石阶上找到等候的师父。'
    result=repair_contract(case,before,after,dict(status='candidate_ready'))
    assert result['repeated_protected_phrases'] and not result['objective_contract_met']


def test_sealed_key_cannot_be_fixed_by_claiming_it_was_already_in_pocket():
    case=next(c for c in cases() if c['id']=='zh-key_custody-1')
    before=copy.deepcopy(case['input']);after=copy.deepcopy(before)
    after['chapters'][1]['text']=after['chapters'][1]['text'].replace(
        '刚从蓝色信封取出的那把黄铜钥匙','早已藏在口袋里的黄铜钥匙')
    result=repair_contract(case,before,after,dict(status='candidate_ready'))
    assert result['forbidden_removed'] and not result['objective_contract_met']
