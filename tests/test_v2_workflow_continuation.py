import json

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from test_v2_runtime import setup, response
from test_v2_editorial_acceptance import prepared
from test_v2_normal_workflow import current_audit, coverage
from agent_runtime.v2.api import create_app
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.worker import tick
from agent_runtime.v2.primitives import digest
from agent_runtime.v2.quality import source_candidates, source_choices


def stopped_workflow(setup):
    store, book, _ = prepared(setup)
    before = '我离开了房间。\n顾延州心想我会回来。'
    with store.tx() as db:
        current = store.get('books', book['id'], db)
        current['brief']['target_chars'] = len(before.replace('\n', ''))
        current['plan']['chapters'][0]['target_chars'] = len(before.replace('\n', ''))
        revision = store.revision(db, current, [dict(number=1, text=before, complete=True)], [], 'fixture', True)
    book = store.get('books', book['id'])
    gateway = Gateway(store, setup[1])
    job = store.create_job(book['id'], book['version'], 'revise', '修正实际视角错误，保留离场事件',
        dict(base_calls=50, hard_calls=60, base_tokens=200000, hard_tokens=400000, hard_cost=None),
        'stopped-workflow', snapshot(store.root, gateway.defaults()), workflow='review_revise_accept')
    issue = dict(id='private-memory', chapter=1, paragraph=2, quote='顾延州心想我会回来。',
        category='视角', defect_type='pov_leak', origin='model', certainty='clear', scope='paragraph',
        reason='叙述者无法知晓他人私人心理', protected=False, status='confirmed', revision=revision['id'])
    report = dict(revision=revision['id'], content_hash=revision['hash'],
        requirements_hash=digest(book['brief']), plan_hash=digest(book['plan']),
        coverage=[], verifications=[], dependencies=[], adjudications=[])
    with store.tx() as db:
        current = store.get('jobs', job['id'], db)
        current.update(status='revision_incomplete', stage='finish', round=2,
            issues=[issue], quality_report=report, workflow_result=dict(acceptance='pending'),
            supplement_attempts={'1':1}, revision_result=dict(state='incomplete', chapters=[1]))
        current['budget'].update(calls=1, tokens=25)
        store.put('jobs', job['id'], current, db)
        target = store.get('books', book['id'], db)
        target.update(quality_report=report, issues=[issue], editorial_targets=[issue])
        store.put('books', book['id'], target, db)
    return store, store.get('books', book['id']), store.get('jobs', job['id']), revision


@pytest.mark.parametrize('valid', [True, False])
def test_api_continues_saved_workflow_without_restarting_and_requires_real_acceptance(setup, valid):
    store, book, old, revision = stopped_workflow(setup)
    seen = []
    def transport(profile, messages, output, json_mode, task):
        p = json.loads(messages[-1]['content']); seen.append(task)
        if task == 'issue_adjudicate':
            return response(json.dumps(dict(decisions=[dict(id=i['id'], disposition='confirmed',
                reason='当前远处心理不可知', evidence=[dict(chapter=1, paragraph=2)]) for i in p['待核验指控']])))
        if task == 'repair':
            return response(json.dumps(dict(patches=[dict(before_evidence=dict(chapter=1, paragraph=2, paragraph_end=2),
                after='房门在我身后关上。', request_ids=['r1'])], protected_change=False)))
        if task == 'repair_check':
            return response(json.dumps(dict(unapproved_change=False, preservation_evidence=dict(chapter=1, paragraph=1),
                request_checks=[dict(request_id=r['id'], status='resolved', preserved=True,
                    no_regression=True, evidence=dict(chapter=1, paragraph=2)) for r in p['修订任务']], fact_checks=[])))
        if task == 'extract': return response('{"facts":[]}')
        if task in {'review', 'pov_review'}:
            return response(json.dumps(dict(issues=[], chapter_checks=coverage(p),
                verifications=[dict(issue_id=r['id'], chapter=1, quote_paragraph=2, status='resolved',
                    preserved=True, no_regression=True, reason='当前稿已删除私人心理') for r in p.get('待验证的原问题', [])])))
        if task == 'manuscript_audit':
            result = current_audit(p)
            if not valid: result['dimensions'][0]['status'] = 'needs_change'
            return response(json.dumps(result))
        if task == 'history_adjudicate':
            return response(json.dumps(dict(issue_decisions=[dict(id=i['id'], status='resolved',
                preserved=True, no_regression=True, reason='只保留离场可知事件', evidence=dict(chapter=1, paragraph=2)) for i in p['历史指控']])))
        raise AssertionError(task)

    client = TestClient(create_app(store.root))
    resumed = client.post(f"/api/v2/jobs/{old['id']}/decisions",
        json=dict(action='continue_revision', expected_version=book['version']))
    assert resumed.status_code == 200, resumed.text
    queued = resumed.json()
    assert queued['id'] == old['id'] and queued['revision'] == revision['id']
    assert queued['workflow_input_revision'] == old['workflow_input_revision']
    assert queued['budget'] == old['budget'] and queued['supplement_attempts'] == {'1':1}
    assert queued['repair_round_limit'] == 4
    assert queued['workflow_continuations'][0]['workflow_result'] == {'acceptance':'pending'}
    assert store.get('revisions', revision['id'])['chapters'][0]['text'] == '我离开了房间。\n顾延州心想我会回来。'
    gateway = Gateway(store, setup[1], transport)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine = Engine(store, gateway, saver)
        for _ in range(15):
            if not tick(store, engine): break
    final = store.get('jobs', old['id'])
    assert seen[:3] == ['issue_adjudicate', 'repair', 'repair_check']
    assert 'plan' not in seen and 'write' not in seen
    assert final['workflow_result']['acceptance'] == ('passed' if valid else 'blocked')
    assert final['workflow_result']['repairs_applied'] == [1]


@pytest.mark.parametrize('change', ['candidate', 'requirements', 'report'])
def test_continuation_rejects_changed_evidence_without_mutating_job(setup, change):
    store, book, job, revision = stopped_workflow(setup)
    with store.tx() as db:
        current = store.get('books', book['id'], db)
        if change == 'candidate': current['candidate'] = 'another-revision'
        if change == 'requirements': current['brief']['constraints'] = '新的作者要求'
        if change == 'report':
            task = store.get('jobs', job['id'], db); task['quality_report']['content_hash'] = 'old-body'
            store.put('jobs', task['id'], task, db)
        store.put('books', book['id'], current, db)
    result = TestClient(create_app(store.root)).post(f"/api/v2/jobs/{job['id']}/decisions",
        json=dict(action='continue_revision', expected_version=book['version']))
    assert result.status_code == 409
    assert store.get('jobs', job['id'])['status'] == 'revision_incomplete'


def test_source_choices_include_late_scene_cues_in_long_chapters():
    text = '\n'.join(f'我走进第{n}间办公室。' for n in range(1, 15))
    revision = dict(chapters=[dict(number=1, text=text)])
    assert source_candidates(revision)[0]['candidates']['direct'] == list(range(1, 15))
    assert source_choices(revision)['1:direct:14']['quote'] == '我走进第14间办公室。'


def test_continuation_can_extend_limits_without_resetting_cumulative_usage(setup):
    store,book,job,revision=stopped_workflow(setup)
    budget={k:v for k,v in job['budget'].items() if k.startswith(('base_','hard_'))}
    budget.update(base_calls=70,hard_calls=80)
    result=TestClient(create_app(store.root)).post(f"/api/v2/jobs/{job['id']}/decisions",
        json=dict(action='continue_revision',expected_version=book['version'],budget=budget))
    assert result.status_code==200,result.text
    final=store.get('jobs',job['id'])
    assert final['budget']['hard_calls']==80 and final['budget']['calls']==1 and final['budget']['tokens']==25
    assert final['revision']==revision['id']


def test_focused_metadata_review_never_turns_other_fields_or_fabricated_quotes_into_header_edits(setup):
    from agent_runtime.v2.workflow_review import metadata_findings
    store,book,job,revision=stopped_workflow(setup)
    store.update_job(job['id'],status='running')
    current=dict(revision,title='当天重逢',lead='三天后重逢。')
    def transport(profile,messages,output,json_mode,task):
        assert task=='review'
        return response(json.dumps(dict(issues=[
            dict(target='title',quote='当天重逢',reason='正文为三年后',category='因果',defect_type='contradiction',certainty='clear'),
            dict(target='lead',quote='原稿没有的句子。',reason='无法核实'),
            dict(target='body/chapter_1',quote='我离开了房间。',reason='不属于本次范围') ])))
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,Gateway(store,setup[1],transport),saver)
        result=metadata_findings(engine,store.get('jobs',job['id']),book,current,'test-metadata')
    assert len(result)==1 and result[0]['target']=='title' and result[0]['chapter']==0
    assert result[0]['status']=='pending' and result[0]['origin']=='model'
    assert current['chapters']==revision['chapters']


def test_numbered_current_evidence_can_select_a_repeated_paragraph_but_cannot_replace_its_quote():
    from agent_runtime.v2.workflow_review import evidence
    revision=dict(chapters=[dict(number=1,text='我没有回头。\n我走出门。\n我没有回头。')])
    assert evidence(revision,dict(chapter=1,paragraph=3))==dict(chapter=1,paragraph=3,quote='我没有回头。')
    assert evidence(revision,dict(chapter=1,paragraph=3,quote='我走出门。')) is None
    assert evidence(revision,dict(chapter=1,quote='我没有回头。')) is None


def test_failed_audit_proposals_reenter_normal_adjudication_without_editing_prose(setup):
    from agent_runtime.v2.workflow_review import audit_findings
    store,book,job,revision=stopped_workflow(setup)
    report=job['quality_report'];report['workflow_audit']=dict(current_manuscript_audit=dict(
        chapters=[dict(chapter=1,status='needs_change',reason='不可知的心理')],dimensions=[]))
    store.update_job(job['id'],status='running',quality_report=report)
    def transport(profile,messages,output,json_mode,task):
        assert task=='review'
        p=json.loads(messages[-1]['content']);assert p['待核验的验收意见'][0]['chapter']==1
        return response(json.dumps(dict(issues=[dict(chapter=1,quote_paragraph=2,quote='顾延州心想我会回来。',
            category='视角',defect_type='pov_leak',certainty='clear',reason='私人心理',protected=False,scope='paragraph')])))
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,Gateway(store,setup[1],transport),saver)
        result=audit_findings(engine,store.get('jobs',job['id']),book,revision,'test-audit-followup')
    assert len(result)==1 and result[0]['status']=='pending'
    assert result[0]['review_source']=='audit_followup'
    assert store.get('revisions',revision['id'])['chapters']==revision['chapters']


def test_final_continuation_runs_independent_audit_but_cannot_certify_unresolved_body(setup):
    store,book,job,revision=stopped_workflow(setup)
    store.update_job(job['id'],status='running',stage='review',workflow_continuations=[{}],repair_round_limit=2)
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content']);seen.append(task)
        if task in {'review','pov_review'}:
            return response(json.dumps(dict(issues=[dict(chapter=1,paragraph=2,quote='顾延州心想我会回来。',
                category='视角',defect_type='pov_leak',certainty='clear',protected=False,reason='远处的私人心理不可知')],chapter_checks=coverage(p,True))))
        if task=='issue_adjudicate':
            return response(json.dumps(dict(decisions=[dict(id=i['id'],disposition='confirmed',reason='当前稿仍有私人心理',
                evidence=[dict(chapter=1,paragraph=2)]) for i in p['待核验指控']])))
        if task=='manuscript_audit':
            result=current_audit(p);result['chapters'][0]['status']='needs_change'
            return response(json.dumps(result))
        if task=='history_adjudicate':
            return response(json.dumps(dict(issue_decisions=[dict(id=i['id'],status='needs_change',reason='当前稿未修好',
                evidence=dict(chapter=1,paragraph=2)) for i in p['历史指控']])))
        raise AssertionError(task)
    gateway=Gateway(store,setup[1],transport)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver);engine.review(dict(job_id=job['id']));engine.finish(dict(job_id=job['id']))
    final=store.get('jobs',job['id'])
    assert 'manuscript_audit' in seen and 'repair' not in seen
    assert final['workflow_result']['manuscript_audit']=='blocked'
    assert final['workflow_result']['acceptance']!='passed'
    assert store.get('books',book['id'])['accepted'] is None
