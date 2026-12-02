"""Incident-derived offline contracts, not simulated model-quality claims."""
from copy import deepcopy
import json
from pathlib import Path
import socket

import pytest

from agent_runtime.v2 import quality_regression as regression
from agent_runtime.v2.quality import locate_patch
from agent_runtime.v2.repair_references import range_quote
from agent_runtime.v2.response_contracts import ResponseContracts
from agent_runtime.v2.revision_safety import mechanical_report


CASES = regression.load_cases()
BY_ID = {c['id']:c for c in CASES}
DEFECTS = [c for c in CASES if c['judge_only']['disposition']=='defect']
CONTROLS = [c for c in CASES if c['judge_only']['disposition']!='defect']


def test_incidents_have_normal_return_memory_plan_and_author_review_controls():
    assert len(CASES)==14 and len(DEFECTS)==3
    assert sum(c['judge_only']['disposition']=='normal' for c in CASES)==9
    assert sum(c['judge_only']['disposition']=='author_review' for c in CASES)==2
    assert {'explicit_return_visit','departure_in_memory','departure_is_only_planned','explicit_ending_refrain','dialogue_callback'} <= set(BY_ID)
    text=regression.DEFAULT_FIXTURE.read_text(encoding='utf-8')
    assert not any(name in text for name in ('林晚','顾延州','沈听澜','922cf63b','OPENAI_COMPATIBLE_API_KEY'))


@pytest.mark.parametrize('case',CASES,ids=lambda c:c['id'])
def test_reference_deletions_pass_without_changing_source_fixture(case):
    before=deepcopy(case)
    reference=regression.reference_candidate(case)
    result=regression.grade_candidate(case,reference)
    assert result['passed'] and result['unrelated_chapters_preserved'] and result['required_content_preserved']
    assert result['body_changed'] is (case in DEFECTS)
    assert case==before


@pytest.mark.parametrize('case',DEFECTS,ids=lambda c:c['id'])
def test_noop_cannot_count_as_successful_repair(case):
    result=regression.grade_candidate(case,deepcopy(case['input']))
    assert not result['passed'] and not result['body_changed']


@pytest.mark.parametrize('case',CONTROLS,ids=lambda c:c['id'])
def test_normal_and_author_review_text_cannot_be_automatically_rewritten(case):
    candidate=deepcopy(case['input'])
    candidate['chapters'][0]['text']='我离开了。'
    result=regression.grade_candidate(case,candidate)
    assert not result['passed'] and not result['unrelated_chapters_preserved']
    assert mechanical_report(case['input']['chapters'][0]['text'],case['input']['chapters'][0]['text'],
        instruction=case['input']['author_notes'])['passed']


@pytest.mark.parametrize('damage',['later_departure','first_achievement','new_return_scene','synonym_departure','drop_chapter','reorder_chapters'])
def test_premature_departure_repair_must_preserve_later_chapter_and_other_text(damage):
    case=BY_ID['premature_departure'];after=regression.reference_candidate(case)
    if damage=='later_departure':
        after['chapters'][1]['text']='交谈结束，我离开了。'
    elif damage=='first_achievement':
        after['chapters'][0]['text']='我站在台阶旁，听见身后有人喊我的名字。'
    elif damage=='new_return_scene':
        after['chapters'][0]['text']+='\n车开到半路，我又让司机掉头回到剧场。'
    elif damage=='synonym_departure':
        after['chapters'][0]['text']+='\n我坐入轿车后排，车辆向河边驶去。'
    elif damage=='drop_chapter':
        after['chapters'].pop()
    else:
        after['chapters'].reverse()
    assert not regression.grade_candidate(case,after)['passed']


@pytest.mark.parametrize('case',DEFECTS,ids=lambda c:c['id'])
def test_stub_repair_response_is_parsed_and_graded_without_claiming_model_quality(case):
    candidate=deepcopy(case['input'])
    op=case['judge_only']['repair']['deletions'][0]
    current=candidate['chapters'][op['chapter']-1]
    ref=dict(chapter=op['chapter'],paragraph=op['start'],paragraph_end=op['end'])
    payload=dict(当前章节=current,JSON_CONTRACT=dict(patches=[]))
    # This local response is an application-contract control, not an LLM prediction.
    stub=dict(text=json.dumps(dict(patches=[dict(before_evidence=ref,after='')]),ensure_ascii=False),finish_reason='stop')
    parsed,_=ResponseContracts().parse(stub,'repair',payload)
    patch=parsed['patches'][0]
    quote=range_quote(current['text'],patch['before_evidence'],current['number'])
    span=locate_patch(current['text'],quote,op['start'],op['end'])
    current['text']=(current['text'][:span[0]]+patch['after']+current['text'][span[1]:]).strip()
    assert regression.grade_candidate(case,candidate)['passed']


def test_short_entry_regression_is_really_caught_by_shared_runtime_guard():
    case=BY_ID['entry_duplicate']
    clean=regression.reference_candidate(case)['chapters'][0]['text']
    report=mechanical_report(clean,case['input']['chapters'][0]['text'])
    assert not report['passed']
    assert any(r['kind']=='new_adjacent_sentence_replay' for r in report['failures'])


def test_private_labels_scope_and_repair_answers_never_enter_review_payload():
    before=regression.review_payload(CASES)
    changed=deepcopy(CASES)
    for c in changed:
        c['id']='SECRET_EXPECTED_ID_'+c['id']
        c['judge_only']['reason']='SECRET_EXPECTED_REASON'
        c['judge_only']['repair']['instruction']='SECRET_EXPECTED_DELETION'
        c['provenance']='SECRET_EXPECTED_ORIGIN'
    after=regression.review_payload(changed)
    assert before==after
    assert 'SECRET_EXPECTED' not in json.dumps(after)


def test_empty_line_left_by_range_deletion_is_allowed_only_in_edited_chapter():
    case=BY_ID['premature_departure'];after=regression.reference_candidate(case)
    after['chapters'][0]['text']+='\n\n'
    assert regression.grade_candidate(case,after)['passed']
    after['chapters'][1]['text']+='\n\n'
    assert not regression.grade_candidate(case,after)['passed']


def test_empty_line_tolerance_never_allows_changing_a_retained_paragraph():
    case=BY_ID['premature_departure'];after=regression.reference_candidate(case)
    after['chapters'][0]['text']=after['chapters'][0]['text'].replace('授奖结束','演出结束')
    assert not regression.grade_candidate(case,after)['passed']


@pytest.mark.parametrize('damage',['duplicate_id','false_paragraph','boolean_range','overlap','normal_delete','empty_result'])
def test_fixture_validator_rejects_invalid_labels_and_scope(tmp_path,damage):
    data=json.loads(regression.DEFAULT_FIXTURE.read_text(encoding='utf-8'))
    case=data['cases'][0]
    if damage=='duplicate_id':data['cases'][1]['id']=case['id']
    elif damage=='false_paragraph':case['judge_only']['evidence'][0]['paragraph']=999
    elif damage=='boolean_range':case['judge_only']['repair']['deletions'][0]['start']=True
    elif damage=='overlap':case['judge_only']['repair']['deletions']*=2
    elif damage=='normal_delete':case['judge_only']['disposition']='normal'
    else:case['judge_only']['repair']['deletions']=[dict(chapter=1,start=1,end=8)]
    path=tmp_path/'cases.json';path.write_text(json.dumps(data),encoding='utf-8')
    with pytest.raises(ValueError):regression.load_cases(path)


def test_offline_runner_is_network_free_and_does_not_use_production_database(monkeypatch):
    def forbidden(*args,**kwargs):
        pytest.fail('离线回归不得访问网络或生产数据库')
    import sqlite3
    monkeypatch.setattr(socket,'create_connection',forbidden)
    monkeypatch.setattr(socket.socket,'connect',forbidden)
    monkeypatch.setattr(sqlite3,'connect',forbidden)
    report=regression.run_offline(CASES)
    assert report['offline_contract_gate']=='passed'
    assert report['model_calls']==0 and report['network_requests']==0
    assert report['real_model_quality']['status']=='not_measured'
    assert all(v is None for k,v in report['real_model_quality'].items() if k!='status')
    assert report['release_quality_gate']=='not_established'


def test_missing_semantic_detection_is_visible_even_when_contract_tests_pass(monkeypatch):
    monkeypatch.setattr(regression,'mechanical_report',lambda *a,**k:dict(passed=True,failures=[]))
    monkeypatch.setattr(regression,'repeated_passages',lambda *a,**k:[])
    report=regression.run_offline(CASES)
    assert report['offline_contract_gate']=='passed'
    assert set(report['current_mechanical_rule_gaps'])=={c['id'] for c in DEFECTS}
    assert report['release_quality_gate']=='not_established' and report['real_model_quality']['recall'] is None


def test_empty_case_set_cannot_be_registered_as_success():
    with pytest.raises(ValueError):regression.run_offline([])


def test_cli_can_write_a_report_but_never_overwrite_a_fixture(tmp_path,capsys):
    fixture_before=regression.DEFAULT_FIXTURE.read_bytes()
    with pytest.raises(ValueError):regression.main(['--output',str(regression.DEFAULT_FIXTURE)])
    assert regression.DEFAULT_FIXTURE.read_bytes()==fixture_before
    output=tmp_path/'offline_report.json'
    assert regression.main(['--output',str(output)])==0
    assert json.loads(output.read_text(encoding='utf-8'))['model_calls']==0
    with pytest.raises(SystemExit) as exc:regression.main(['--live'])
    assert exc.value.code==2
