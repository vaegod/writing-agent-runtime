import copy
import json
import threading
import time
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, new_job, response
from agent_runtime.v2.gateway import FormatError
from agent_runtime.v2.efficiency import (compact_payload, basis, cached_chapter_checks,
    remember_chapter_checks, record_progress, stalled, repairable_chapters)
from agent_runtime.v2.quality import coverage_report, automatic_issue
from agent_runtime.v2.workflow_review import adjudicate
from agent_runtime.v2.repair_policy import failed_chapters, revision_outcome
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.api import create_app
from agent_runtime.v2.primitives import digest, Conflict
from agent_runtime.v2.request_stream import bounded_stream, RequestStopped


def test_numbered_compaction_preserves_original_validation_payload_and_all_prose():
    text = '我推开门。\n\n他递来一封信。'
    payload = dict(当前章节=dict(number=1,text=text,complete=True),
        当前段落定位=[dict(paragraph=1,text='我推开门。'),dict(paragraph=2,text='他递来一封信。')])
    saved = copy.deepcopy(payload)
    public = compact_payload('repair', payload)
    assert payload == saved and 'text' not in public['当前章节']
    assert [r['text'] for r in public['当前段落定位']] == ['我推开门。','他递来一封信。']
    assert public['当前章节']['number'] == 1
    malformed = copy.deepcopy(payload)
    malformed['当前段落定位'][1]['text'] = '不完整的副本。'
    assert compact_payload('repair', malformed) == malformed
    after = dict(修改前='旧文。',修改后=text,
        修改后段落=[dict(id=1,text='我推开门。'),dict(id=2,text='他递来一封信。')])
    assert '修改后' not in compact_payload('repair_check',after)
    assert after['修改后'] == text
    assert compact_payload('write',payload) == payload
    size=lambda value:len(json.dumps(value,ensure_ascii=False).encode('utf-8'))
    assert size(public)<size(payload)


@pytest.mark.parametrize('unknown',[False,True])
def test_upgrade_reuses_equivalent_old_payload_and_keeps_unknown_billing_blocked(setup,unknown):
    store,settings=setup;seen=[]
    def transport(*args):
        seen.append(1)
        if unknown:raise TimeoutError('unknown response')
        return response('{"patches":[],"protected_change":false}')
    gateway,book,job=new_job(store,settings,transport)
    compile_current=gateway.compile
    gateway.compile=lambda *a,**kw:compile_current(*a,compact=False)
    text='我推开门。\n我收到一封信。'
    payload=dict(当前章节=dict(number=1,text=text),
        当前段落定位=[dict(paragraph=n,text=p) for n,p in enumerate(text.splitlines(),1)])
    if unknown:
        with pytest.raises(Conflict):gateway.call(job['id'],'pre-upgrade','repair',payload,role='editor',json_mode=True)
    else:gateway.call(job['id'],'pre-upgrade','repair',payload,role='editor',json_mode=True)
    from agent_runtime.v2.gateway import Gateway
    updated=Gateway(store,settings,transport)
    if unknown:
        with pytest.raises(Conflict,match='未知'):updated.call(job['id'],'pre-upgrade','repair',payload,role='editor',json_mode=True)
    else:
        assert updated.call(job['id'],'pre-upgrade','repair',payload,role='editor',json_mode=True)['text'].startswith('{')
    assert seen==[1] and store.get('jobs',job['id'])['budget']['calls']==1
    different=dict(payload,本次要求='另一个作者要求')
    with pytest.raises(Conflict,match='内容发生变化'):
        updated.call(job['id'],'pre-upgrade','repair',different,role='editor',json_mode=True)


def cached_fixture():
    job = dict(instruction='保持第一人称',snapshot=dict(files={'rule':dict(hash='rules-v1')},profiles={'editor':{'model':'same'}}))
    book = dict(brief=dict(pov='第一人称'),plan=dict(narrator_name='甲'))
    revision = dict(id='one',chapters=[dict(number=1,text='我推开门。'),dict(number=2,text='我收到信。')])
    data = dict(chapter_checks=[dict(chapter=n,pov='pass',quote=c['text'],reason='亲历',
        segments=[dict(start=1,end=1,source='direct',quote_paragraph=1,source_paragraph=1)])
        for n,c in enumerate(revision['chapters'],1)])
    cov = coverage_report(revision,data,[],True)
    job['review_reuse'] = remember_chapter_checks(job,book,revision,data,cov,[])
    return job,book,revision


def test_chapter_cache_reuses_earlier_text_but_invalidates_downstream_changes():
    job,book,revision = cached_fixture()
    changed = copy.deepcopy(revision);changed['id']='two';changed['chapters'][1]['text']='我把信收好。'
    assert [c['chapter'] for c in cached_chapter_checks(job,book,changed)] == [1]
    assert cached_chapter_checks(job,book,changed,excluded={1}) == []
    changed['chapters'][0]['text']='我关上门。'
    assert cached_chapter_checks(job,book,changed) == []


@pytest.mark.parametrize('change',['brief','plan','instruction','profile','source'])
def test_changed_author_contract_or_model_policy_never_reuses_a_pass(change):
    job,book,revision = cached_fixture()
    if change in {'brief','plan'}:book[change]['new']='new requirement'
    elif change=='instruction':job['instruction']='新的要求'
    elif change=='profile':job['snapshot']['profiles']['editor']['model']='different'
    else:job['snapshot']['files']['rule']['hash']='rules-v2'
    assert cached_chapter_checks(job,book,revision) == []


def test_incomplete_source_map_or_uncertain_result_is_not_cached():
    job,book,revision=cached_fixture()
    data=dict(chapter_checks=[dict(chapter=1,pov='pass',quote='我推开门。',segments=[])])
    fresh=copy.deepcopy(job);fresh.pop('review_reuse')
    stored=remember_chapter_checks(fresh,book,revision,data,[dict(chapter=1,pov='pass')],[])
    assert stored['pov']=={}


def test_unchanged_local_judgment_is_reused_and_new_brief_forces_model_call(setup):
    store,settings=setup;seen=[]
    def transport(profile,messages,output,json_mode,task):
        seen.append(task);p=json.loads(messages[-1]['content'])
        return response(json.dumps(dict(decisions=[dict(id=i['id'],disposition='confirmed',reason='存在明确私心',
            evidence=[dict(chapter=1,paragraph=1)]) for i in p['待核验指控']])))
    gateway,book,job=new_job(store,settings,transport,count=2)
    revision=dict(id='one',chapters=[dict(number=1,text='他心想我会回来。'),dict(number=2,text='我走出门。')])
    issue=dict(id='i',chapter=1,paragraph=1,quote='他心想我会回来。',category='视角',defect_type='pov_leak',
        origin='model',status='pending',reason='明确的他人私心',related_evidence=[])
    engine=NS(store=store,gateway=gateway)
    assert adjudicate(engine,job,book,revision,[issue],'first')[0][0]['status']=='confirmed'
    later=copy.deepcopy(revision);later['id']='two';later['chapters'][1]['text']='我关上门。'
    items,checks=adjudicate(engine,job,book,later,[dict(issue,id='new-id')],'second')
    assert seen==['issue_adjudicate'] and checks[0]['reused_from_revision']=='one'
    assert items[0]['adjudication']['revision']=='two'
    altered=copy.deepcopy(book);altered['brief']['constraints']='允许第三人称'
    adjudicate(engine,job,altered,later,[issue],'third')
    assert len(seen)==2


def test_self_disavowed_issue_is_pending_without_paid_adjudication(setup):
    store,settings=setup
    def forbidden(*args):raise AssertionError('No model call should occur')
    gateway,book,job=new_job(store,settings,forbidden,count=1)
    issue=dict(id='i',chapter=1,paragraph=1,quote='时钟显示22:05。',category='因果',defect_type='contradiction',
        status='confirmed',origin='model',reason='21:46加十九分钟等于22:05，计算正确，此处无矛盾。',related_evidence=[dict(chapter=1,quote='21:46')])
    items,checks=adjudicate(NS(store=store,gateway=gateway),job,book,
        dict(id='r',chapters=[dict(number=1,text=issue['quote'])]),[issue],'negative')
    assert items[0]['status']=='pending' and checks[0]['disposition']=='uncertain'
    assert not automatic_issue(issue) and store.get('jobs',job['id'])['budget']['calls']==0
    assert automatic_issue(dict(issue,reason='计算正确，但日期与前章冲突。'))


def test_confirmed_verdict_cannot_override_its_own_no_defect_reason(setup):
    store,settings=setup
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content'])
        return response(json.dumps(dict(decisions=[dict(id=i['id'],disposition='confirmed',
            reason='计算正确，无矛盾。',evidence=[dict(chapter=1,paragraph=1)]) for i in p['待核验指控']])))
    gateway,book,job=new_job(store,settings,transport,count=1)
    issue=dict(id='i',chapter=1,paragraph=1,quote='我看了时钟。',category='因果',defect_type='contradiction',
        origin='model',status='pending',reason='时间需要核对',related_evidence=[dict(chapter=1,quote='我看了时钟。')])
    result,checks=adjudicate(NS(store=store,gateway=gateway),job,book,
        dict(id='r',chapters=[dict(number=1,text='我看了时钟。')]),[issue],'conflicting-reason')
    assert result[0]['status']=='pending' and checks[0]['disposition']=='uncertain'
    assert not store.get('jobs',job['id']).get('review_reuse',{}).get('decisions')


def test_two_failed_edits_stop_same_input_without_hiding_unresolved_issue(setup):
    store,settings=setup
    def forbidden(*args):raise AssertionError('Stalled edits must not call model')
    gateway,book,job=new_job(store,settings,forbidden,count=1)
    text='我说：“旧台词。”'
    with store.tx() as db:
        b=store.get('books',book['id'],db)
        b['plan']=dict(chapters=[dict(number=1,goal='修正台词',target_chars=100)])
        revision=store.revision(db,b,[dict(number=1,text=text,complete=True)],[],job['id'],True)
    book=store.get('books',book['id'])
    issue=dict(id='author',chapter=1,paragraph=1,quote=text,category='作者要求',origin='author',
        status='confirmed',reason='修正台词',suggestion='修正台词')
    job.update(stage='repair',revision=revision['id'],repair_queue=[1],issues=[issue],instruction='修正台词')
    record_progress(job,book,text,text,[issue],False,None,'first')
    record_progress(job,book,text,text,[issue],False,None,'second')
    assert stalled(job,book,revision,issue) and repairable_chapters(job,book,revision,[issue])==[]
    store.update_job(job['id'],**{k:job[k] for k in ('stage','revision','repair_queue','issues','instruction','repair_progress')})
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    result=store.get('jobs',job['id'])
    assert result['budget']['calls']==0 and result['failed_repairs']['1']['stalled']
    assert failed_chapters(result)==[] and revision_outcome(result)['state']=='incomplete'
    assert store.get('revisions',revision['id'])['chapters'][0]['text']==text
    edited=dict(revision,chapters=[dict(number=1,text='我说：“新的台词。”')])
    assert not stalled(result,book,edited,issue)
    assert not stalled(dict(result,instruction='换一项新的明确要求'),book,revision,issue)


def test_validated_progress_resets_stagnation_count():
    job,book,revision=cached_fixture();job['repair_progress']={}
    issue=dict(id='i',chapter=1,quote='我推开门。',category='视角',origin='model',defect_type='pov_leak')
    record_progress(job,book,'我推开门。','我推开门。',[issue],False,None,'failed')
    validation=dict(effective_issue_checks=[dict(issue_id='i',status='resolved',preserved=True,
        no_regression=True,quote='我关上门。')])
    record_progress(job,book,'我推开门。','我关上门。',[issue],True,validation,'fixed')
    assert all(r['failures']==0 for r in job['repair_progress'].values())


def test_duplicate_author_requirements_and_replay_count_one_attempt():
    job,book,revision=cached_fixture()
    issue=dict(id='i',chapter=1,quote='我推开门。',category='作者要求',origin='author',reason='改为关门。')
    duplicate=dict(issue,reason='作者要求尚未应用：改为关门。')
    record_progress(job,book,'我推开门。','我推开门。',[issue,duplicate],False,None,'one-call')
    record_progress(job,book,'我推开门。','我推开门。',[issue],False,None,'one-call')
    assert len(job['repair_progress'])==1
    assert next(iter(job['repair_progress'].values()))['failures']==1


def test_worker_records_two_failed_attempts_then_skips_third_request(setup):
    store,settings=setup;seen=[]
    def transport(profile,messages,output,json_mode,task):
        assert task=='repair';seen.append(task)
        return response('{"patches":[],"protected_change":false,"unresolved_requests":[]}')
    gateway,book,job=new_job(store,settings,transport,count=1)
    text='我说：“旧台词。”'
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        current['plan']=dict(chapters=[dict(number=1,goal='修改台词',target_chars=100)])
        revision=store.revision(db,current,[dict(number=1,text=text,complete=True)],[],job['id'],True)
    issue=dict(id='author',chapter=1,paragraph=1,quote=text,category='作者要求',origin='author',
        status='confirmed',reason='改成新的台词',suggestion='改成新的台词')
    store.update_job(job['id'],revision=revision['id'],stage='repair',repair_queue=[1],issues=[issue],instruction='改成新的台词')
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        for number in (1,2,3):
            store.update_job(job['id'],repair_queue=[1],round=number)
            engine.repair(dict(job_id=job['id']))
    result=store.get('jobs',job['id'])
    assert seen==['repair','repair'] and result['budget']['calls']==2
    assert result['failed_repairs']['1']['stalled'] and failed_chapters(result)==[]
    assert revision_outcome(result)['state']=='incomplete'


def test_review_stage_reuses_only_unaffected_source_checks_and_keeps_main_review(setup):
    store,settings=setup;seen=[]
    def transport(profile,messages,output,json_mode,task):
        payload=json.loads(messages[-1]['content'])
        seen.append((task,[c['chapter'] for c in payload.get('正文',[])]))
        if task=='review':return response('{"issues":[]}')
        assert task=='pov_review'
        checks=[dict(chapter=c['chapter'],pov='pass',quote=c['paragraphs'][0]['text'],reason='亲历',
            segments=[dict(start=1,end=len(c['paragraphs']),source='direct',quote_paragraph=1,source_paragraph=1)])
            for c in payload['正文']]
        return response(json.dumps(dict(issues=[],chapter_checks=checks)))
    gateway,book,job=new_job(store,settings,transport,count=2)
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        current['plan']=dict(chapters=[dict(number=i,goal='完成事件',target_chars=100) for i in (1,2)])
        revision=store.revision(db,current,[dict(number=1,text='我推开门。',complete=True),
            dict(number=2,text='我收到信。',complete=True)],[],job['id'],True)
    store.update_job(job['id'],kind='review',stage='review',revision=revision['id'])
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        engine.review(dict(job_id=job['id']))
        with store.tx() as db:
            current=store.get('books',book['id'],db)
            changed=store.revision(db,current,[dict(number=1,text='我推开门。',complete=True),
                dict(number=2,text='我把信收好。',complete=True)],[],job['id'],True)
        store.update_job(job['id'],stage='review',round=1,revision=changed['id'])
        engine.review(dict(job_id=job['id']))
        store.update_job(job['id'],stage='review',round=2)
        engine.review(dict(job_id=job['id']))
    assert [s for s in seen if s[0]=='review']==[('review',[1,2])]*3
    assert [s for s in seen if s[0]=='pov_review']==[('pov_review',[1,2]),('pov_review',[2])]
    result=store.get('jobs',job['id'])
    assert result['efficiency_stats']['pov_chapters_reused']==3


@pytest.mark.parametrize('finish,text',[(None,'{}'),('stop',''),('stop','   ')])
def test_empty_or_unfinished_response_does_not_buy_format_retry(setup,finish,text):
    store,settings=setup;seen=[]
    def transport(*args):seen.append(1);return response(text,finish)
    gateway,book,job=new_job(store,settings,transport)
    with pytest.raises(FormatError,match='未自动重发'):
        gateway.structured(job['id'],'empty','review',dict(JSON_CONTRACT=dict(issues=[])))
    assert len(seen)==1 and store.get('jobs',job['id'])['budget']['calls']==1


@pytest.mark.parametrize('where',['create','read','keepalive','first'])
def test_total_deadline_interrupts_blocked_reads_and_keepalives(where):
    release=threading.Event()
    class Stream:
        def __iter__(self):
            if where=='read':release.wait(2)
            while not release.is_set():
                yield object()
                time.sleep(.005)
        def close(self):release.set()
    class Client:
        def __init__(self):self.chat=NS(completions=NS(create=self.create))
        def create(self,**kwargs):
            if where in {'create','first'}:release.wait(2)
            return Stream()
        def close(self):release.set()
        def __enter__(self):return self
        def __exit__(self,*args):self.close()
    start=time.monotonic()
    try:
        with pytest.raises(RequestStopped,match='首数据' if where=='first' else '总时间'):
            list(bounded_stream(Client(),{},deadline=1 if where=='first' else .06,
                first_chunk_timeout=.04 if where=='first' else 1))
        assert time.monotonic()-start < .8
        assert release.wait(.5)
    finally:
        release.set()


def test_cancellation_interrupts_waiting_without_another_chunk():
    release=threading.Event();cancel=threading.Event()
    class Stream:
        def __iter__(self):
            yield 'first'
            release.wait(2)
        def close(self):release.set()
    class Client:
        chat=NS(completions=NS(create=lambda **k:Stream()))
        def __enter__(self):return self
        def __exit__(self,*args):release.set()
        def close(self):release.set()
    stream=bounded_stream(Client(),{},deadline=2,cancelled=cancel.is_set)
    try:
        assert next(stream)=='first'
        cancel.set()
        with pytest.raises(RequestStopped,match='暂停'):next(stream)
        assert release.wait(.5)
    finally:release.set();stream.close()


def test_usage_endpoint_separates_settled_cost_and_unknown_reservation_without_mutation(setup):
    store,settings=setup;attempts=[]
    def transport(*args):
        attempts.append(1)
        if len(attempts)==1:return response('{"facts":[]}')
        raise TimeoutError('unknown response')
    gateway,book,job=new_job(store,settings,transport)
    gateway.call(job['id'],'known','extract',{})
    with pytest.raises(Conflict):gateway.call(job['id'],'unknown','extract',{})
    before=store.get('jobs',job['id'])
    result=TestClient(create_app(store.root)).get('/api/v2/jobs/'+job['id']+'/usage')
    assert result.status_code==200
    assert result.json()['usage_priced_rmb']==pytest.approx(.00018)
    assert result.json()['reserved_rmb']>0 and result.json()['unknown_requests']==1
    assert result.json()['wallet_verified'] is False
    assert store.get('jobs',job['id'])==before
    store.update_job(job['id'],review_reuse={'internal':'large cache'},repair_progress={'internal':'attempts'})
    api_job=TestClient(create_app(store.root)).get('/api/v2/jobs/'+job['id']).json()
    assert 'review_reuse' not in api_job and 'repair_progress' not in api_job
    assert 'review_reuse' not in store.projection(book['id'])['jobs'][0]


def test_unknown_call_blocks_other_operations_until_explicit_retry_generation(setup):
    store,settings=setup;seen=[]
    def transport(*args):
        seen.append(1)
        if len(seen) in {1,3}:raise TimeoutError('unknown response')
        return response('{"facts":[]}')
    gateway,book,job=new_job(store,settings,transport)
    with pytest.raises(Conflict):gateway.call(job['id'],'first','extract',{})
    with pytest.raises(Conflict,match='停止其他新增'):gateway.call(job['id'],'another-stage','extract',{})
    assert seen==[1] and store.get('jobs',job['id'])['budget']['calls']==1
    store.update_job(job['id'],reuse_completed_calls=True,retry_generation=1)
    assert gateway.call(job['id'],'another-stage','extract',{})['text']=='{"facts":[]}'
    with pytest.raises(Conflict):gateway.call(job['id'],'new-unknown','extract',{})
    with pytest.raises(Conflict,match='停止其他新增'):gateway.call(job['id'],'later-stage','extract',{})
    assert len(seen)==3 and store.get('jobs',job['id'])['budget']['calls']==3
