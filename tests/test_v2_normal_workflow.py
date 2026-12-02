import json
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from test_v2_runtime import setup, response
from test_v2_editorial_acceptance import prepared
from agent_runtime.v2.api import create_app
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.worker import tick
from agent_runtime.v2.editorial import acceptance_state, DIMENSIONS
from agent_runtime.v2.workflow_review import evidence


def current_audit(payload):
    return dict(summary='当前稿完整核验', chapters=[dict(chapter=c['chapter'],status='pass',
        reason='当前亲历场景',evidence=[dict(chapter=c['chapter'],paragraph=1)]) for c in payload['正文']],
        dimensions=[dict(name=n,status='pass',reason='当前原文支持',evidence=[dict(chapter=1,paragraph=1)])
            for n in sorted(DIMENSIONS)],issue_decisions=[])


def coverage(payload, issue=False):
    return [dict(chapter=c['chapter'],pov='issue' if issue else 'pass',quote_paragraph=1,
        reason='逐段核对',segments=[dict(start=1,end=len(c['paragraphs']),source='direct',
            quote_paragraph=1,source_quote=c['paragraphs'][0]['text'])]) for c in payload['正文']]


@pytest.mark.parametrize('repair,disputed', [(False,False), (True,False), (False,True)])
def test_normal_api_worker_workflow_repairs_real_defect_or_dismisses_false_alarm(setup, repair, disputed):
    store,book,old=prepared(setup)
    original='我离开了房间。\n顾延州心想她会回来。' if repair else old['chapters'][0]['text']
    corrected='我离开了房间。\n房门在我身后关上。'
    historical='旧稿中他心里想了很多。'
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        current['brief']['target_chars']=len(original.replace('\n',''))
        current['plan']['chapters'][0]['target_chars']=len(original.replace('\n',''))
        current['editorial_targets']=[dict(id='historical',chapter=1,quote=historical,reason='核对旧的私人心理',origin='model')]
        current['memory_dirty']=True
        revision=store.revision(db,current,[dict(number=1,text=original,complete=True)],[],'fixture',True)
    calls=[]
    def transport(profile,messages,output,json_mode,task):
        payload=json.loads(messages[-1]['content']);calls.append(task)
        if task in {'review','pov_review'}:
            if '已裁定的指控' in payload:
                return response(json.dumps(dict(issues=[],chapter_checks=coverage(payload))))
            changed=payload['正文'][0]['paragraphs'][-1]['text']=='房门在我身后关上。'
            issue=dict(chapter=1,paragraph=2 if repair else 1,quote='顾延州心想她会回来。' if repair else original,
                category='视角',defect_type='pov_leak',reason='私人内心' if repair else '普通第一人称不能报告自身经历',
                certainty='clear',protected=False,scope='paragraph')
            return response(json.dumps(dict(issues=[] if changed else [issue],chapter_checks=coverage(payload,(repair or disputed) and not changed),
                verifications=[dict(issue_id=i['id'],status='resolved',quote='房门在我身后关上。',
                    preserved=True,no_regression=True,reason='已删除私下心理，保留离场')
                    for i in payload.get('待验证的原问题',[]) ])))
        if task=='issue_adjudicate':
            return response(json.dumps(dict(decisions=[dict(id=i['id'],disposition='confirmed' if repair else 'dismissed',
                reason='明确他人私心' if repair else '主角亲历并非越界',
                evidence=[dict(chapter=1,paragraph=2 if repair else 1)]) for i in payload['待核验指控']])))
        if task=='repair':
            return response(json.dumps(dict(patches=[dict(before='顾延州心想她会回来。',after='房门在我身后关上。')],protected_change=False)))
        if task=='repair_check':
            return response(json.dumps(dict(unapproved_change=False,preservation_quote='我离开了房间。',
                request_checks=[dict(request_id=i['id'],status='resolved',quote='房门在我身后关上。',
                    preserved=True,no_regression=True,reason='保留离场，删除不可知内心') for i in payload['修订任务']])))
        if task=='extract':
            return response('{"facts":[]}')
        if task=='manuscript_audit':
            assert historical not in messages[-1]['content']
            assert '历史问题描述' not in payload
            return response(json.dumps(current_audit(payload)))
        if task=='history_adjudicate':
            assert '旧引文与指控均不是当前事实' in payload['任务']
            return response(json.dumps(dict(issue_decisions=[dict(id=i['id'],status='resolved',preserved=True,
                no_regression=True,reason='当前稿仅亲历动作',evidence=dict(chapter=1,paragraph=1)) for i in payload['历史指控']])))
        raise AssertionError(task)
    client=TestClient(create_app(store.root));book=store.get('books',book['id'])
    data=dict(expected_version=book['version'],kind='revise',workflow='review_revise_accept',
        instruction='审查并修复有明确原文依据的事实问题，保持视角与结局',idempotency_key='normal-worker-test',
        budget=dict(base_calls=20,hard_calls=30,base_tokens=300000,hard_tokens=600000))
    reply=client.post(f"/api/v2/books/{book['id']}/jobs",json=data)
    assert reply.status_code==202,reply.text
    job=reply.json();assert job['stage']=='review' and job['workflow']=='review_revise_accept'
    # Idempotency and the worker both use the ordinary production endpoints/services.
    assert client.post(f"/api/v2/books/{book['id']}/jobs",json=data).json()['id']==job['id']
    gateway=Gateway(store,setup[1],transport)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        for _ in range(15):
            if store.get('jobs',job['id'])['status'] not in {'queued','running'}:break
            assert tick(store,engine)
    final=store.get('jobs',job['id']);current=store.get('books',book['id']);rev=store.get('revisions',current['candidate'])
    assert final['status']=='candidate_ready',final.get('error')
    assert rev['chapters'][0]['text']==(corrected if repair else original)
    assert acceptance_state(current,rev)['state']=='passed'
    assert current['editorial_acceptance']['origin']=='automatic_manuscript_review'
    assert current['accepted'] is None
    assert final['workflow_result']['origin']=='normal_worker_workflow'
    assert final['workflow_result']['repairs_applied']==([1] if repair else [])
    view=client.get(f"/api/v2/jobs/{job['id']}/workflow-result").json()
    assert view['result']==final['workflow_result'] and view['input_revision']==revision['id']
    assert 'issue_adjudicate' in calls and 'history_adjudicate' in calls
    assert ('repair' in calls)==repair
    if disputed:
        assert calls.count('pov_review')==2


@pytest.mark.parametrize('ref', [dict(chapter=1,paragraph=999),dict(chapter=1,paragraph=True),
    dict(chapter=999,paragraph=1),dict(chapter=1,quote='不存在的引文')])
def test_model_evidence_cannot_resolve_invalid_references(ref):
    assert evidence(dict(chapters=[dict(number=1,text='我走出门。')]),ref) is None


def test_workflow_cannot_be_used_to_force_unscoped_author_rewriting(setup):
    store,book,revision=prepared(setup)
    client=TestClient(create_app(store.root))
    result=client.post(f"/api/v2/books/{book['id']}/jobs",json=dict(expected_version=book['version'],
        kind='revise',workflow='review_revise_accept',chapter_scope=[1],instruction='重写',idempotency_key='invalid-whole-workflow'))
    assert result.status_code==422


@pytest.mark.parametrize('valid_dependency',[True,False])
def test_worker_rechecks_invalid_sources_and_missing_continuity_without_fabricating_pass(setup,valid_dependency):
    store,book,old=prepared(setup)
    chapters=[dict(number=1,text='我走进房间。',complete=True),dict(number=2,text='第二天，我回到了家。',complete=True)]
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        current['brief'].update(chapter_count=2,target_chars=sum(len(c['text']) for c in chapters))
        current['plan']['chapters']=[dict(number=n,goal='推进当前事件',target_chars=10) for n in [1,2]]
        revision=store.revision(db,current,chapters,[],'fixture',True)
        revision['impacts']=[dict(chapter=2,changed_chapters=[1])]
        store.put('revisions',revision['id'],revision,db)
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content']);seen.append(task)
        if task in {'review','pov_review'}:
            rows=coverage(p)
            if '来源候选原文' not in p:
                for row in rows:row['segments'][0]['source_quote']='天气非常晴朗。'
            return response(json.dumps(dict(issues=[],chapter_checks=rows)))
        if task=='dependency_review':
            return response(json.dumps(dict(dependency_checks=[dict(chapter=2,status='pass',reason='明确次日回家',
                evidence=dict(chapter=2,paragraph=1 if valid_dependency else 999))])))
        if task=='manuscript_audit':return response(json.dumps(current_audit(p)))
        raise AssertionError(task)
    gateway=Gateway(store,setup[1],transport);current=store.get('books',book['id'])
    job=store.create_job(book['id'],current['version'],'revise','审查当前全文',
        dict(base_calls=20,hard_calls=30,base_tokens=300000,hard_tokens=600000,hard_cost=None),
        'recheck-normal-worker',snapshot(store.root,gateway.defaults()),workflow='review_revise_accept')
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        for _ in range(6):
            if store.get('jobs',job['id'])['status'] not in {'queued','running'}:break
            assert tick(store,engine)
    current=store.get('books',book['id']);final=store.get('revisions',current['candidate'])
    result=store.get('jobs',job['id'])['workflow_result']
    assert final['chapters']==chapters and result['coverage_passed']==2 and result['repairs_applied']==[]
    assert 'dependency_review' in seen
    assert result['acceptance']==('passed' if valid_dependency else 'pending')


@pytest.mark.parametrize('text',['从前，我把稿子收了起来。','以前，我一直在这里工作。'])
def test_explicit_personal_recollection_is_a_valid_source_hint(text):
    from agent_runtime.v2.quality import coverage_report
    revision=dict(id='r',chapters=[dict(number=1,text=text)])
    row=dict(chapter=1,pov='pass',quote_paragraph=1,segments=[dict(start=1,end=1,source='remembered',
        quote_paragraph=1,source_quote=text)])
    assert coverage_report(revision,dict(chapter_checks=[row]),[],True)[0]['pov']=='pass'


@pytest.mark.parametrize('key,source,expected',[('1:direct:2','direct','pass'),('1:direct:1','direct','unchecked'),
    ('2:direct:2','direct','unchecked'),('1:direct:2','reported','unchecked'),([], 'direct','unchecked')])
def test_typed_source_choice_requires_current_chapter_category_and_existing_hint(key,source,expected):
    from agent_runtime.v2.quality import coverage_report
    revision=dict(id='r',chapters=[dict(number=1,text='天色暗了。\n我走进房间。')])
    row=dict(chapter=1,pov='pass',quote_paragraph=1,segments=[dict(start=1,end=2,source=source,
        quote_paragraph=2,source_key=key)])
    assert coverage_report(revision,dict(chapter_checks=[row]),[],True)[0]['pov']==expected


@pytest.mark.parametrize('finished',[True,False])
def test_restore_unfinalized_writer_snapshot_uses_chapter_completeness_not_quality(setup,finished):
    store,book,old=prepared(setup)
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        source=store.revision(db,current,[dict(number=1,text='我走进房间。',complete=finished)],[],'writer',False)
    client=TestClient(create_app(store.root));current=store.get('books',book['id'])
    reply=client.post(f"/api/v2/books/{book['id']}/versions/{source['id']}/restore",json=dict(expected_version=current['version']))
    assert reply.status_code==200,reply.text
    restored=reply.json()
    assert restored['chapters']==source['chapters'] and restored['hash']==source['hash']
    assert restored['complete'] is finished
    assert client.get(f"/api/v2/books/{book['id']}/acceptance").json()['state']!='passed'

