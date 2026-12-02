"""Offline automatic-cycle regressions; production stages with fake transports."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, new_job, response
from test_v2_bug_audit import seed_repair
from test_v2_normal_workflow import coverage
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.worker import tick
from agent_runtime.v2.efficiency import record_progress
from agent_runtime.v2.primitives import digest, Conflict
from agent_runtime.v2.lifecycle import validate_progress
from agent_runtime.v2.repair_policy import failed_chapters
from agent_runtime.v2.workflow_review import adjudicate
from agent_runtime.v2.review_stopping import (begin_round, content, expression_advisories,
    no_round_progress, note_local_progress, remember_review, review_basis, finish_round_verification)


def fixture():
    job = dict(instruction='核对事实', round=1, snapshot=dict(files={'rule':dict(hash='one')},
        profiles={'editor':dict(model='editor-v1')}))
    book = dict(brief=dict(pov='第一人称'), plan=dict(chapters=[dict(number=1,goal='离场')]))
    revision = dict(id='before', complete=True, title='标题', lead='导语', facts=[],
        chapters=[dict(number=1,text='我推开门。\n我收好信。',complete=True)])
    issue = dict(id='i',chapter=1,paragraph=2,quote='我收好信。',category='视角',origin='model',
        defect_type='pov_leak',status='confirmed',reason='原有指控')
    return job,book,revision,issue


@pytest.mark.parametrize('change',['identity','round','budget','model_reason'])
def test_bookkeeping_changes_are_not_new_review_evidence(change):
    job,book,rev,issue=fixture()
    old=review_basis(job,book,rev)
    if change=='identity': rev['id']='another-id'
    elif change=='round': job['round']=9
    elif change=='budget': job['budget']=dict(hard_calls=999)
    else: job['issues']=[dict(issue,id='new-id',reason='换一种说法')]
    assert review_basis(job,book,rev)==old


@pytest.mark.parametrize('change',['prose','title','lead','brief','plan','instruction','facts',
                                  'impacts','model','rule_source','scope','retained','continuation'])
def test_real_evidence_or_author_contract_invalidates_repeat_stop(change):
    job,book,rev,issue=fixture()
    old=review_basis(job,book,rev)
    if change=='prose': rev['chapters'][0]['text']='我关上门。'
    elif change in {'title','lead'}: rev[change]+='新要求'
    elif change in {'brief','plan'}: book[change]['new']='新事实'
    elif change=='instruction': job['instruction']='保留副歌，只纠正时间'
    elif change=='facts': rev['facts']=[dict(content='作者确认的新事实',status='author_confirmed')]
    elif change=='impacts': rev['impacts']=[dict(chapter=1,reason='新增依赖')]
    elif change=='model': job['snapshot']['profiles']['editor']['model']='editor-v2'
    elif change=='rule_source': job['snapshot']['files']['rule']['hash']='two'
    elif change=='scope': job['chapter_scope']=[1]
    elif change=='retained': book['retained_issues']=[dict(quote=issue['quote'])]
    else: job['workflow_continuations']=[dict(revision=rev['id'])]
    assert review_basis(job,book,rev)!=old


def test_policy_changes_invalidate_completed_review(monkeypatch):
    job,book,rev,_=fixture()
    old=review_basis(job,book,rev)
    monkeypatch.setattr('agent_runtime.v2.efficiency.policy_hash',lambda:'new-code')
    assert review_basis(job,book,rev)!=old


@pytest.mark.parametrize('proof',['missing','uncertain','wrong_quote','regression','resolved'])
def test_changed_words_need_current_verified_progress(proof):
    job,book,rev,issue=fixture()
    begin_round(job,book,rev)
    old=rev['chapters'][0]['text'];new='我推开门。\n我锁好信。'
    check=dict(issue_id='i',status='resolved',preserved=True,no_regression=True,quote='我锁好信。')
    if proof=='uncertain': check['status']='uncertain'
    if proof=='wrong_quote': check['quote']='正文不存在的证明'
    if proof=='regression': check['no_regression']=False
    validation=None if proof=='missing' else dict(effective_issue_checks=[check])
    record_progress(job,book,old,new,[issue],True,validation,'attempt')
    rev['chapters'][0]['text']=new
    if proof=='missing':
        assert not no_round_progress(job,book,rev)  # One first verification is still necessary.
        finish_round_verification(job,book,rev,[])
    assert no_round_progress(job,book,rev)==(proof!='resolved')


def test_old_success_cannot_substitute_for_this_round_and_cycle_back_stops():
    job,book,rev,issue=fixture()
    text=rev['chapters'][0]['text']
    job['repair_progress']={'old':dict(op='old',chapter=1,after_hash=digest(text),verified_progress=True)}
    begin_round(job,book,rev)
    assert no_round_progress(job,book,rev)
    remember_review(job,book,rev)
    rev['chapters'][0]['text']='我关上门。'
    remember_review(job,book,rev)
    rev['chapters'][0]['text']=text
    assert any(r['basis']==review_basis(job,book,rev) for r in job['automatic_review_history'])


def test_normal_local_correction_is_progress_but_unrelated_evidence_is_not():
    job,book,rev,_=fixture()
    begin_round(job,book,rev)
    rev['chapters'][0]['text']='我推开门。\n我收好信，锁上抽屉。'
    assert no_round_progress(job,book,rev)
    note_local_progress(job,1,rev['chapters'][0]['text'],'exact_loop_removed')
    assert not no_round_progress(job,book,rev)
    job['instruction']='新的定向要求'
    assert not no_round_progress(job,book,rev)


def test_later_chapters_are_not_abandoned_before_the_round_finishes():
    job,book,rev,_=fixture()
    job['repair_queue']=[1,2]
    begin_round(job,book,rev)
    job['repair_queue']=[2]
    assert not no_round_progress(job,book,rev)
    job['repair_queue']=[]
    assert no_round_progress(job,book,rev)


@pytest.mark.parametrize('status,code,revision',[
    ('candidate_ready','no_verified_progress','r'),
    ('revision_incomplete','fake','r'),
    ('revision_incomplete','no_verified_progress','old'),
])
def test_finish_transition_does_not_bypass_existing_guards(status,code,revision):
    job=dict(stage='finish',status=status,round=1,revision='r',
             automatic_stop=dict(code=code,revision=revision))
    with pytest.raises(Conflict): validate_progress('repair',job)


def author_issue(text):
    return dict(id='author',chapter=1,paragraph=2,quote=text,category='作者要求',origin='author',
        status='confirmed',reason='调整末句动作',suggestion='调整末句动作')


def test_empty_repair_stops_after_one_round_without_paid_review_or_supplement(setup):
    store,settings=setup;calls=[]
    def transport(profile,messages,output,json_mode,task):
        calls.append(task)
        assert task=='repair'
        return response('{"patches":[]}')
    gateway,book,job=new_job(store,settings,transport,count=1)
    text='我推开门。\n我收好信。'
    initial=seed_repair(store,book,job,text,[author_issue('我收好信。')])
    store.update_job(job['id'],kind='revise')
    accepted=store.get('books',book['id'])['accepted']
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        engine.repair(dict(job_id=job['id']))
        engine.repair(dict(job_id=job['id']))
        assert not tick(store,engine)
    final=store.get('jobs',job['id'])
    assert calls==['repair'] and final['budget']['calls']==1
    assert final['status']=='revision_incomplete' and final['automatic_stop']['code']=='no_verified_progress'
    assert final['revision']==initial['id'] and final['issues']
    assert final['revision_result']['state']=='incomplete' and failed_chapters(final)==[]
    assert store.get('books',book['id'])['candidate']==initial['id']
    assert store.get('books',book['id'])['accepted']==accepted
    assert store.get('revisions',initial['id'])['chapters'][0]['text']==text


@pytest.mark.parametrize('resolved',[False,True])
def test_real_changed_candidate_only_reenters_review_after_verified_improvement(setup,resolved):
    store,settings=setup;calls=[]
    old,new='我收好信。','我锁好信。'
    text='我推开门。\n'+old
    def transport(profile,messages,output,json_mode,task):
        calls.append(task);payload=json.loads(messages[-1]['content'])
        if task=='repair': return response(json.dumps(dict(patches=[dict(before=old,after=new)])))
        assert task=='repair_check'
        return response(json.dumps(dict(unapproved_change=False,preservation_evidence=dict(chapter=1,paragraph=1),
            fact_checks=[],request_checks=[dict(request_id=r['id'],status='resolved' if resolved else 'uncertain',
                preserved=True,no_regression=True,evidence=dict(chapter=1,paragraph=2),reason='逐项当前原文核对')
                for r in payload['修订任务']])))
    gateway,book,job=new_job(store,settings,transport,count=1)
    initial=seed_repair(store,book,job,text,[author_issue(old)])
    store.update_job(job['id'],kind='revise',defer_memory_refresh=True)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        engine.repair(dict(job_id=job['id']))
        current=store.get('jobs',job['id'])
        assert current['revision']!=initial['id']
        engine.extract(dict(job_id=job['id']))
        engine.repair(dict(job_id=job['id']))
    final=store.get('jobs',job['id'])
    assert calls==['repair','repair_check']
    assert store.get('revisions',final['revision'])['chapters'][0]['text']=='我推开门。\n'+new
    if resolved:
        assert final['stage']=='review' and not final.get('automatic_stop')
    else:
        assert final['status']=='revision_incomplete' and final['automatic_stop']['code']=='no_verified_progress'


def test_completed_same_evidence_review_is_not_bought_again_after_round_change(setup):
    store,settings=setup
    def forbidden(*args): raise AssertionError('Must not buy a repeated review')
    gateway,book,job=new_job(store,settings,forbidden,count=1)
    initial=seed_repair(store,book,job,'我推开门。',[])
    job=store.get('jobs',job['id']);book=store.get('books',book['id'])
    remember_review(job,book,initial)
    store.update_job(job['id'],kind='revise',stage='review',round=5,
        automatic_review_history=job['automatic_review_history'])
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).review(dict(job_id=job['id']))
    final=store.get('jobs',job['id'])
    assert final['budget']['calls']==0 and final['revision']==initial['id']
    assert final['automatic_stop']['code']=='unchanged_review_basis'
    assert final['status']=='revision_incomplete'


@pytest.mark.parametrize('verdict',['resolved','unresolved','uncertain'])
def test_short_edit_gets_one_necessary_verification_and_no_unproductive_second_round(setup,verdict):
    store,settings=setup;calls=[]
    old,new='他心里暗自决定明天离开。','他站起身，我把门推开。'
    def transport(profile,messages,output,json_mode,task):
        calls.append(task);payload=json.loads(messages[-1]['content'])
        if task=='repair': return response(json.dumps(dict(patches=[dict(before=old,after=new)])))
        assert task=='review'
        return response(json.dumps(dict(issues=[],chapter_checks=coverage(payload),
            verifications=[dict(issue_id=i['id'],status=verdict,quote=new,preserved=True,
                no_regression=True,reason='当前稿的第一次逐项复核') for i in payload['待验证的原问题']])))
    gateway,book,job=new_job(store,settings,transport,count=1)
    issue=dict(id='original',chapter=1,paragraph=1,quote=old,category='视角',status='confirmed',reason='私人心理')
    initial=seed_repair(store,book,job,old,[issue])
    store.update_job(job['id'],kind='revise',defer_memory_refresh=True)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        engine.repair(dict(job_id=job['id']))
        engine.extract(dict(job_id=job['id']))
        engine.repair(dict(job_id=job['id']))
        assert store.get('jobs',job['id'])['stage']=='review'
        engine.review(dict(job_id=job['id']))
        first=store.get('jobs',job['id'])
        engine.review(dict(job_id=job['id']))  # Replay does not downgrade or re-bill a completed node.
    final=store.get('jobs',job['id'])
    assert calls==['repair','review'] and final==first
    assert final['revision']!=initial['id']
    if verdict=='resolved':
        assert not final.get('automatic_stop') and final['verification_targets']==[]
    else:
        assert final['status']=='revision_incomplete' and final['automatic_stop']['code']=='no_verified_progress'
        assert final['verification_targets']


@pytest.mark.parametrize('change',['instruction','confirmed_fact'])
def test_new_author_evidence_still_runs_actual_review_stage(setup,change):
    store,settings=setup;calls=[]
    def transport(profile,messages,output,json_mode,task):
        calls.append(task);payload=json.loads(messages[-1]['content'])
        assert task in {'review','pov_review'}
        return response(json.dumps(dict(issues=[],chapter_checks=coverage(payload))))
    gateway,book,job=new_job(store,settings,transport,count=1)
    initial=seed_repair(store,book,job,'我推开门。',[])
    job=store.get('jobs',job['id']);book=store.get('books',book['id'])
    remember_review(job,book,initial)
    store.update_job(job['id'],kind='revise',stage='review',repair_queue=[],
        automatic_review_history=job['automatic_review_history'])
    if change=='instruction': store.update_job(job['id'],instruction='作者新增要求：核对信的主人')
    else:
        with store.tx() as db:
            current=store.get('books',book['id'],db)
            changed=store.revision(db,current,initial['chapters'],
                [dict(kind='event',content='作者已确认开门动作',quote='我推开门。',chapter=1,status='author_confirmed')],job['id'],True)
        store.update_job(job['id'],revision=changed['id'])
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).review(dict(job_id=job['id']))
    assert calls==['review'] and not store.get('jobs',job['id']).get('automatic_stop')


def test_deterministic_duplicate_cleanup_is_not_mistaken_for_stagnation(setup):
    store,settings=setup
    def forbidden(*args): raise AssertionError('Local cleanup needs no provider')
    gateway,book,job=new_job(store,settings,forbidden,count=1)
    block='我收好桌上的账本，向门外走去。这一次我终于明白，真正需要改变的是我自己面对生活的选择，门外的雨一直没有停。'
    text='\n'.join([block]*3)
    issue=dict(id='copies',chapter=1,paragraph=1,quote=block,category='重复',status='confirmed',origin='machine')
    initial=seed_repair(store,book,job,text,[issue])
    store.update_job(job['id'],kind='revise',defer_memory_refresh=True)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        engine.repair(dict(job_id=job['id']))
        changed=store.get('jobs',job['id'])
        assert changed['revision']!=initial['id']
        engine.extract(dict(job_id=job['id']))
        engine.repair(dict(job_id=job['id']))
        engine.repair(dict(job_id=job['id']))
    final=store.get('jobs',job['id'])
    assert final['stage']=='review' and not final.get('automatic_stop')
    assert final['budget']['calls']==0
    assert store.get('revisions',final['revision'])['chapters'][0]['text']==block


def style_issue(identifier,quote,reason='总结句重复，建议统一收束'):
    return dict(id=identifier,chapter=1,paragraph=1,quote=quote,category='重复',
        defect_type='replayed_event',origin='model',status='pending',reason=reason)


def test_optional_expression_suggestions_skip_adjudication_and_keep_author_and_hard_issues(setup):
    store,settings=setup
    def forbidden(*args): raise AssertionError('Preferences do not need paid adjudication')
    gateway,book,job=new_job(store,settings,forbidden,count=1)
    _,_,revision,_=fixture()
    soft=[style_issue('s1','我收好信。'),dict(style_issue('s2','我推开门。'),category='语言',defect_type='preference')]
    judged,checks=adjudicate(SimpleNamespace(store=store,gateway=gateway),job,book,revision,soft,'optional')
    assert checks==[] and all(i['status']=='dismissed' and i['advisory'] for i in judged)
    author=dict(soft[0],id='a',origin='author',status='confirmed')
    hard=dict(soft[0],id='h',category='因果',defect_type='contradiction',status='confirmed',origin='machine',check='departure_order')
    normal_replay=dict(soft[0],id='event',reason='同一事件在当前时间线再次发生',status='confirmed')
    original=deepcopy(judged)
    output=expression_advisories(judged+[author,hard,normal_replay],revision)
    assert judged==original and author in output and hard in output and normal_replay in output
    groups=[r for r in output if r.get('advisory_sources')]
    assert len(groups)==1 and len(groups[0]['advisory_sources'])==2 and groups[0]['status']=='dismissed'
    assert len(groups[0]['related_evidence'])==1


def test_real_review_consolidates_preferences_once_without_repair_or_judge_calls(setup):
    store,settings=setup;calls=[]
    text='我推开门。\n我收好信。'
    def transport(profile,messages,output,json_mode,task):
        calls.append(task);payload=json.loads(messages[-1]['content'])
        assert task in {'review','pov_review'}
        rows=[style_issue('s1','我推开门。'),dict(style_issue('s2','我收好信。'),paragraph=2,category='语言',defect_type='preference')]
        return response(json.dumps(dict(issues=rows,chapter_checks=coverage(payload))))
    gateway,book,job=new_job(store,settings,transport,count=1)
    initial=seed_repair(store,book,job,text,[])
    store.update_job(job['id'],kind='revise',stage='review',workflow='review_revise_accept',
                     workflow_input_revision=initial['id'],repair_queue=[])
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).review(dict(job_id=job['id']))
    final=store.get('jobs',job['id'])
    assert calls==['review'] and final['stage']=='finish'
    assert len(final['issues'])==1 and len(final['issues'][0]['advisory_sources'])==2
    assert final['issues'][0]['advisory'] and final['repair_queue']==[]
    assert final['round']==1 and final['revision']==initial['id']
    assert store.get('revisions',initial['id'])['chapters'][0]['text']==text
