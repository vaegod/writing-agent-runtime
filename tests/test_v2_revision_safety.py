from copy import deepcopy
import pytest
from agent_runtime.v2.revision_safety import (
    clock_times,temporal_conflict,mechanical_report,fact_proof,new_repetitions,source_context)
from agent_runtime.v2.quality import automatic_issue


@pytest.mark.parametrize('start,end,elapsed,conflict',[
    ('深夜十一点半','凌晨一点','十分钟后',True),
    ('深夜十一点半','十一点四十分','十分钟后',False),
    ('23:50','凌晨零点十分','二十分钟后',False),
    ('23:50','零点十分','二十分钟后',False),
    ('23:50','十二点十分','二十分钟后',False),
    ('下午两点十分','下午两点四十分','半个小时后',False),
    ('上午九点','上午十点','十分钟后',True)])
def test_explicit_elapsed_time_is_computed(start,end,elapsed,conflict):
    result=temporal_conflict('我在'+start+'离开办公室。',elapsed+'，我上车，时钟指向'+end+'。')
    assert bool(result)==conflict


def test_memory_and_explicit_broken_clock_are_not_arithmetic_facts():
    assert temporal_conflict('我在23:30离开。','十分钟后，我想起那年凌晨一点的事。') is None
    assert temporal_conflict('我在23:30离开。','十分钟后，时钟坏了，仍指向凌晨一点。') is None
    assert clock_times('我在14:20上车。')[0]['minutes']==860


def test_repair_cannot_add_same_outcome_twice_or_hide_time_by_removing_day():
    outcome='弟弟随我进山，我们在石阶上找到等候的师父。'
    assert new_repetitions(outcome,outcome+outcome)
    assert not new_repetitions(outcome+outcome,outcome)
    bad=mechanical_report('十分钟后，我上车，仍是周五凌晨一点。','十分钟后，我上车，钟指向凌晨一点。',
        '我在星期五深夜十一点半离开。','修正时间矛盾')
    assert not bad['passed'] and bad['failures'][0]['expected_minutes']==1420
    assert mechanical_report('十分钟后，我上车，凌晨一点。','十分钟后，我上车，十一点四十分。',
        '我在深夜十一点半离开。','修正时间矛盾')['passed']


def test_normal_summaries_missing_detail_and_same_occurrence_do_not_get_repair_permission():
    assert not automatic_issue(dict(category='重复',defect_type='replayed_event',quote='他没有来参加婚礼。',
        reason='最后一句是对缺席事实的完全重复陈述，属于叙述冗余。',
        related_evidence=[dict(quote='朋友一直在找他。')]))
    assert not automatic_issue(dict(category='因果',defect_type='contradiction',quote='半年后前台把信转给我。',
        reason='旧公司前台不可能在搬家时仍在旧地转交信件，时空逻辑矛盾。',
        related_evidence=[dict(quote='我在新办公室读信。')]))
    assert not automatic_issue(dict(category='因果',defect_type='contradiction',quote='he then woke up again .',
        reason='中间缺乏再次入睡的描述，缺乏逻辑前提。',related_evidence=[dict(quote='he woke up .')]))
    assert automatic_issue(dict(category='重复',defect_type='replayed_event',chapter=2,paragraph=2,
        quote='我又递出同一张车票，领到同一笔退票款。',reason='同一事件重复发生',
        related_evidence=[dict(chapter=1,paragraph=1,quote='我递出车票，拿到退款。')]))


def test_fact_check_requires_pinned_premise_and_unique_current_claim():
    requests=[dict(id='r',issue_id='i',kind='change',instruction='修正钥匙归属矛盾')]
    issues=[dict(id='i',category='作者要求')]
    context=[dict(chapter=1,paragraph=1,text='我把黄铜钥匙封在信封里。')]
    row=dict(request_id='r',premise_chapter=1,premise_quote='我把黄铜钥匙封在信封里。',
        after_quote='我拿出另一把铁钥匙。',status='resolved',no_new_assumptions=True,no_regression=True,
        resolution='distinct_entity',premise_value='信封',after_value='口袋')
    assert fact_proof(requests,issues,dict(fact_checks=[row]),row['after_quote'],context)[0]['status']=='resolved'
    bad=deepcopy(row);bad['after_quote']='我拿出早藏口袋的黄铜钥匙。';bad['resolution']='same_entity_same_state'
    assert fact_proof(requests,issues,dict(fact_checks=[bad]),bad['after_quote'],context)[0]['status']=='unresolved'
    bad['premise_quote']='不存在的前提'
    assert fact_proof(requests,issues,dict(fact_checks=[bad]),bad['after_quote'],context)[0]['status']=='uncertain'
    assert fact_proof(requests,issues,dict(fact_checks=[row]),row['after_quote']*2,context)[0]['status']=='uncertain'
    assert fact_proof(requests,issues,{},row['after_quote'],context)[0]['status']=='uncertain'


def test_premise_can_cross_contiguous_paragraphs_but_not_missing_sources():
    requests=[dict(id='r',issue_id='i',kind='change',instruction='修正时间矛盾')]
    premise='我在20:50出门。\n我二十分钟后到车站。'
    row=dict(request_id='r',premise_chapter=1,premise_quote=premise,after_quote='我在21:10上车。',
        status='resolved',resolution='correct_time',no_new_assumptions=True,no_regression=True)
    context=[dict(chapter=1,paragraph=1,text='我在20:50出门。'),dict(chapter=1,paragraph=2,text='我二十分钟后到车站。')]
    assert fact_proof(requests,[],dict(fact_checks=[row]),row['after_quote'],context)[0]['status']=='resolved'
    context[1]['paragraph']=3
    assert fact_proof(requests,[],dict(fact_checks=[row]),row['after_quote'],context)[0]['status']=='uncertain'


def test_source_context_preserves_paragraph_positions_and_is_bounded():
    revision=dict(chapters=[dict(number=1,text='我放好钥匙。\n'+'无关文字。'*2000),dict(number=2,text='我进门。'),
        dict(number=3,text='我带着账本离开。'),dict(number=4,text='以后发生的事情。')])
    result=source_context(revision,2,'钥匙')
    assert result[0]==dict(chapter=1,paragraph=1,text='我放好钥匙。')
    assert all(r['chapter'] in {1,3} for r in result)
    assert sum(len(r['text']) for r in result)<=4800
