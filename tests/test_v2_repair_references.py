import json
import pytest
from agent_runtime.v2.repair_references import RepairReferences
from agent_runtime.v2.repair_brief import aggregate_checks
from agent_runtime.v2.response_contracts import ResponseContracts
from agent_runtime.v2.revision_safety import source_context, fact_proof, new_repetitions
from agent_runtime.v2.quality import pov_patch_guard
from agent_runtime.v2.quality import verification_report
from agent_runtime.v2.quality import locate_patch
from agent_runtime.v2.primitives import digest


def tasks():
    return [dict(id=n, issue_id=n, kind='change', instruction='删除不可知的私下场景',
        quote='他在办公室摔了手机。', paragraph=2, paragraph_end=2) for n in ['first', 'second']]


def test_duplicate_allegations_get_one_short_task_but_keep_all_evidence_obligations():
    refs = RepairReferences(tasks())
    assert [r['id'] for r in refs.public] == ['r1']
    body = '我离开了大楼。\n我走向公交站。'
    raw = dict(unapproved_change=False, preservation_evidence=dict(chapter=3, paragraph=1),
        request_checks=[dict(request_id='r1', status='resolved', preserved=True, no_regression=True,
            evidence=dict(chapter=3, paragraph=2))])
    parsed, _ = ResponseContracts().parse(dict(text=json.dumps(raw), finish_reason='stop'),
        'repair_check', dict(JSON_CONTRACT=dict(request_checks=[])))
    checked = refs.validation(parsed, body, 3)
    result, details = aggregate_checks(tasks(), checked, body, True)
    assert {r['issue_id'] for r in result} == {'first', 'second'}
    assert all(r['status']=='resolved' and r['preserved'] is True for r in result)
    assert len(details) == 2 and raw.get('preservation_quote') is None
    assert refs.edits(dict(patches=[dict(request_ids=['r1'], before='旧句。', after='新句。')]))['patches'][0]['request_ids'] == ['first','second']


@pytest.mark.parametrize('ref', [dict(chapter=3,paragraph=999),dict(chapter=4,paragraph=1),dict(chapter=3,paragraph=True)])
def test_invalid_model_paragraph_never_becomes_evidence(ref):
    refs = RepairReferences(tasks())
    body = '我离开了大楼。\n我走向公交站。'
    checked = refs.validation(dict(unapproved_change=False,preservation_evidence=dict(chapter=3,paragraph=1),
        request_checks=[dict(request_id='r1',status='resolved',preserved=True,no_regression=True,
            evidence=ref,quote='我走向公交站。')]), body, 3)
    result, _ = aggregate_checks(tasks(), checked, body, True)
    assert all(r['status']=='uncertain' for r in result)


def test_numbered_repeated_paragraph_is_valid_but_unpinned_repeated_quote_is_not():
    refs = RepairReferences(tasks()); body='我没有回头。\n我走出门。\n我没有回头。'
    raw=dict(unapproved_change=False,preservation_evidence=dict(chapter=3,paragraph=2),
        request_checks=[dict(request_id='r1',status='resolved',preserved=True,no_regression=True,
            evidence=dict(chapter=3,paragraph=3))])
    result, _ = aggregate_checks(tasks(),refs.validation(raw,body,3),body,True)
    assert all(r['status']=='resolved' for r in result)
    raw['request_checks'][0].pop('evidence');raw['request_checks'][0]['quote']='我没有回头。'
    result, _ = aggregate_checks(tasks(),refs.validation(raw,body,3),body,True)
    assert all(r['status']=='uncertain' for r in result)


def test_unknown_task_id_and_missing_no_regression_are_not_inferred():
    refs=RepairReferences(tasks());body='我走向公交站。'
    for task_id, no_regression in [('r9',True),('r1',False)]:
        raw=dict(unapproved_change=False,preservation_evidence=dict(chapter=3,paragraph=1),
            request_checks=[dict(request_id=task_id,status='resolved',preserved=True,no_regression=no_regression,
                evidence=dict(chapter=3,paragraph=1))])
        result,_=aggregate_checks(tasks(),refs.validation(raw,body,3),body,True)
        assert all(r['status']=='uncertain' for r in result)


def test_same_chapter_fact_proof_uses_unchanged_premise_and_rejects_new_self_support():
    before='我看着完好的大楼。\n我站在大楼的废墟前。'
    after='我看着完好的大楼。\n我站在大楼门口。'
    issue=dict(id='i',category='因果')
    request=dict(id='i',issue_id='i',kind='change',instruction='纠正建筑状态矛盾',quote=before.splitlines()[1])
    refs=RepairReferences([request])
    context=source_context(dict(chapters=[dict(number=1,text=before)]),1,request['instruction'],[issue],after=after)
    raw=dict(fact_checks=[dict(request_id='r1',premise_evidence=dict(chapter=1,paragraph=1),
        after_evidence=dict(chapter=1,paragraph=2),status='resolved',resolution='remove_conflicting_claim',
        no_new_assumptions=True,no_regression=True)])
    checked=refs.validation(raw,after,1,context)
    assert fact_proof([request],[issue],checked,after,context)[0]['status']=='resolved'
    raw['fact_checks'][0]['premise_evidence']['paragraph']=2
    checked=refs.validation(raw,after,1,context)
    assert fact_proof([request],[issue],checked,after,context)[0]['status']=='uncertain'


def test_existing_news_elsewhere_does_not_authorize_new_remote_scene_source():
    before='他在办公室来回踱步。\n我在另一端看财经新闻，报道只有股价。'
    after='财经新闻里，他在办公室来回踱步。\n我在另一端看财经新闻，报道只有股价。'
    assert pov_patch_guard(before,after)
    assert not pov_patch_guard(before,before.replace('看财经新闻','读财经新闻'))


def test_new_repeated_action_is_detected_when_only_trailing_description_changes():
    first='雨水顺着他苍白的脸颊滑落，分不清是雨还是泪。'
    second='雨水顺着他苍白的脸颊滑落，混着泥水，模糊了他的脸。'
    assert new_repetitions(first,first+'\n'+second)
    assert not new_repetitions(first+'\n'+second,first)


@pytest.mark.parametrize('origin,valid,expected', [('model',True,'dismissed'),('author',True,'unresolved'),('model',False,'unresolved')])
def test_false_model_allegation_can_be_retracted_on_unchanged_current_prose(origin,valid,expected):
    text='沈听澜走上前，轻轻拨开顾延州的手。\n我拉起沈听澜的手，转身走向门口。'
    revision=dict(id='r',chapters=[dict(number=1,text=text)])
    target=dict(id='old',chapter=1,category='因果',origin=origin,before_hash=digest(text),reason='声称缺少松手动作')
    checked=verification_report(revision,[target],dict(verifications=[dict(issue_id='old',status='dismissed',
        preserved=True,no_regression=True,quote=text.splitlines()[0] if valid else '不存在的松手动作',reason='原文已明确拨开手')]))
    assert checked[0]['status']==expected


def test_unique_literal_patch_survives_off_by_one_range_but_ambiguous_text_does_not():
    text='我转身离开。\n门在身后关上。\n风铃停了。'
    # The model forgot that its literal before includes the preceding line.
    start,stop=locate_patch(text,'我转身离开。\n门在身后关上。',2,2)
    assert text[start:stop]=='我转身离开。\n门在身后关上。'
    repeated='我没有回头。\n风铃停了。\n我没有回头。'
    assert locate_patch(repeated,'我没有回头。',2,2) is None
    assert locate_patch(text,'门在身后关上。',True,True) is None
    assert locate_patch(text,'门在身后关上。',999,999) is None


def test_short_dialogue_action_block_cannot_be_copied_at_patch_boundary():
    block='“晚晚……”\n他的声音哽咽了。'
    before='顾延州的手指微微颤抖。\n'+block
    after='顾延州的手指微微颤抖。\n'+block+'\n'+block
    assert any(r['kind']=='new_adjacent_replay' for r in new_repetitions(before,after))
    assert not new_repetitions(after,after)
    assert not new_repetitions(after,before)


def test_model_range_deletion_resolves_exact_current_prose_without_copying_it():
    body='我走出门。\n\n他在办公室摔了手机。\n\n他踢倒了椅子。\n\n我走向公交站。'
    raw=dict(patches=[dict(request_ids=['r1'],before_evidence=dict(chapter=3,paragraph=2,paragraph_end=3),after='')])
    data,_=ResponseContracts().parse(dict(text=json.dumps(raw),finish_reason='stop'),'repair',
        dict(当前章节=dict(number=3,text=body)))
    patch=RepairReferences(tasks()).edits(data,body,3)['patches'][0]
    assert patch['before']=='他在办公室摔了手机。\n\n他踢倒了椅子。'
    assert patch['request_ids']==['first','second'] and patch['after']==''
    start,stop=locate_patch(body,patch['before'],patch['paragraph'],patch['paragraph_end'])
    assert body[:start]+body[stop:]=='我走出门。\n\n\n\n我走向公交站。'


@pytest.mark.parametrize('ref', [dict(chapter=4,paragraph=1),dict(chapter=3,paragraph=True),
    dict(chapter=3,paragraph=99),dict(chapter=3,paragraph=2,paragraph_end=1)])
def test_range_patch_rejects_another_chapter_boolean_or_invalid_bounds(ref):
    raw=dict(patches=[dict(before_evidence=ref,after='')])
    with pytest.raises(ValueError,match='before_evidence'):
        ResponseContracts().parse(dict(text=json.dumps(raw),finish_reason='stop'),'repair',
            dict(当前章节=dict(number=3,text='我走出门。\n我没有回头。')))


@pytest.mark.parametrize('after',[None,False,123])
def test_missing_or_nontext_after_cannot_silently_delete_current_prose(after):
    raw=dict(patches=[dict(before='我走出门。',after=after)])
    with pytest.raises(ValueError,match='after'):
        ResponseContracts().parse(dict(text=json.dumps(raw),finish_reason='stop'),'repair',{})
    raw['patches'][0].pop('after')
    with pytest.raises(ValueError,match='after'):
        ResponseContracts().parse(dict(text=json.dumps(raw),finish_reason='stop'),'repair',{})


def test_patch_only_contract_rejects_conflicting_full_text_and_local_edits():
    raw=dict(patches=[dict(before='我走出门。',after='我走向公交站。')],replacement='我还坐在办公室。')
    with pytest.raises(ValueError,match='不能返回replacement'):
        ResponseContracts().parse(dict(text=json.dumps(raw),finish_reason='stop'),'repair',
            dict(JSON_CONTRACT=dict(patches=[])))


def test_current_quote_replaces_both_ends_of_a_historical_paragraph_span():
    from agent_runtime.v2.quality import bind_current_issues
    old=dict(id='old',chapter=1,quote='我关上门。\n我走向公交站。',paragraph=40,paragraph_end=78,revision='historical')
    revision=dict(chapters=[dict(number=1,text='天亮了。\n\n我关上门。\n\n我走向公交站。')])
    current=bind_current_issues([old],revision)[0]
    assert (current['paragraph'],current['paragraph_end'])==(2,3)
    assert current['id']=='old' and current['revision']=='historical'
    assert old['paragraph_end']==78


@pytest.mark.parametrize('first,second,expected', [
    ((10,30),(15,20),[(10,30,'')]),
    ((10,20),(15,30),[(10,30,'')]),
    ((10,20),(10,20),[(10,20,'')]),
    ((10,20),(20,30),[(10,20,''),(20,30,'')]),
])
def test_nested_crossing_duplicate_and_adjacent_deletions_have_one_unambiguous_result(first,second,expected):
    from agent_runtime.v2.quality import add_patch_span
    spans=[]
    assert add_patch_span(spans,first,'') and add_patch_span(spans,second,'')
    assert sorted(spans)==expected


def test_conflicting_replacement_and_deletion_still_reject_overlap():
    from agent_runtime.v2.quality import add_patch_span
    spans=[(10,30,'替换内容')]
    assert not add_patch_span(spans,(15,20),'')
    assert spans==[(10,30,'替换内容')]


def test_multiple_preservation_citations_use_only_valid_model_selected_current_paragraphs():
    refs=RepairReferences(tasks());body='我走出门。\n我走向公交站。'
    data=refs.validation(dict(unapproved_change=False,preservation_evidence=dict(chapter=3,paragraphs=[2,1])),body,3)
    assert data['preservation_quote']=='我走向公交站。'
    assert [r['paragraph'] for r in data['preservation_references']]==[2,1]
    invalid=refs.validation(dict(unapproved_change=False,preservation_evidence=dict(chapter=3,paragraphs=[2,999])),body,3)
    assert invalid['preservation_quote']==''
