"""Failures seen in the real original-manuscript run, exercised in production stages."""
import json
from copy import deepcopy

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from test_v2_runtime import setup, new_job, response
from test_v2_editorial_acceptance import prepared
from test_v2_normal_workflow import coverage, current_audit
from test_v2_bug_audit import seed_repair
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.worker import tick
from agent_runtime.v2.primitives import digest
from agent_runtime.v2.quality import normalize_issue, locate_patch, coverage_report, automatic_issue, advisory_issue, pov_patch_guard
from agent_runtime.v2.repair_brief import request_report, aggregate_checks, edit_requests
from agent_runtime.v2.repair_policy import revision_outcome
from agent_runtime.v2.workflow_review import reconcile_verifications, reconcile_coverage


@pytest.mark.parametrize('kind',['pov_leak/identity_name','pov_leak／identity_name','pov_leak'])
def test_mixed_pov_labels_resolve_to_one_executable_type(kind):
    original=dict(category='视角/称谓',defect_type=kind)
    fixed=normalize_issue(original)
    assert fixed['category']=='视角' and fixed['defect_type']=='pov_leak'
    assert original['category']=='视角/称谓'


@pytest.mark.parametrize('reason',['总结句在全文多次出现','口号式结尾反复出现','模板化结尾，没有新内容'])
def test_refrain_is_a_language_suggestion_even_when_model_calls_it_an_event(reason):
    issue=dict(origin='model',category='重复',defect_type='replayed_event',reason=reason,
        quote='这场火葬场，才刚刚烧完。',related_evidence=[dict(chapter=2,paragraph=2,quote='这场火葬场，才刚刚烧完。')],chapter=1,paragraph=1)
    assert advisory_issue(issue) and not automatic_issue(issue)


def test_paragraph_anchor_selects_one_repeated_occurrence_and_rejects_wrong_location():
    source='我走出门。\n\n雨停了。\n\n我走出门。'
    assert locate_patch(source,'我走出门。') is None
    assert locate_patch(source,'我走出门。',3)==(source.rindex('我'),len(source))
    assert locate_patch(source,'我走出门。',2) is None
    assert locate_patch(source,'我走出门。',True) is None
    assert locate_patch(source,'我没有走出门。',3) is None


@pytest.mark.parametrize('text,source_paragraph,expected',[
    ('他想起了那年她离开时的眼神。\n我坐在咖啡馆里。',2,'unchecked'),
    ('顾延州坐在办公室里。\n与此同时，城市另一端的咖啡馆里。\n我坐在窗边。',3,'unchecked'),
    ('他坐在办公室里。\n我站在门口，看着他把笔放下。',2,'pass'),
    ('他告诉我，他想起了那年她离开时的眼神。\n我听着他说完。',2,'pass'),
])
def test_one_presence_cue_cannot_cover_private_memory_or_remote_scene(text,source_paragraph,expected):
    revision=dict(id='r',chapters=[dict(number=1,text=text)])
    n=len([p for p in text.splitlines() if p.strip()])
    row=dict(chapter=1,pov='pass',quote_paragraph=1,segments=[dict(start=1,end=n,source='direct',
        quote_paragraph=1,source_paragraph=source_paragraph)])
    assert coverage_report(revision,dict(chapter_checks=[row]),[],True)[0]['pov']==expected


def test_repair_proof_accepts_only_unique_original_content_with_formatting_changes():
    text='我走出门。\n\n雨停了。'
    requests=[dict(id='r',issue_id='i',instruction='离开')]
    valid=dict(unapproved_change=False,preservation_quote='我走出门。\n雨停了。',
        request_checks=[dict(request_id='r',status='resolved',preserved=True,no_regression=True,quote='我走出门。\n雨停了。')])
    checks,report=aggregate_checks(requests,valid,text,True)
    assert checks[0]['status']=='resolved' and report[0]['quote']==text
    assert valid['preservation_quote']==text
    valid['request_checks'][0]['quote']='我走出门。\n暴雨一直下。'
    assert request_report(requests,valid,text)[0]['status']=='uncertain'
    valid['request_checks'][0]['quote']='我走出门。'
    valid['request_checks'][0]['no_regression']=False
    assert request_report(requests,valid,text,True)[0]['status']=='uncertain'


def test_confirmed_but_unqueued_issue_cannot_silently_pass_acceptance():
    job=dict(workflow='review_revise_accept',issues=[dict(id='i',chapter=0,status='pending')],
        quality_report=dict(adjudications=[dict(id='i',disposition='confirmed',reason='标题与正文时间冲突')]))
    result=revision_outcome(job)
    assert result['state']=='incomplete' and result['chapters']==[0]


@pytest.mark.parametrize('regression',[False,True])
@pytest.mark.parametrize('kind',['pov_leak/identity_name','identity_name'])
def test_normal_worker_mixed_person_correction_requires_context_no_regression(setup,regression,kind):
    store,book,old=prepared(setup)
    before='我走进办公室。\n林晚正坐在工位上，专注地修改着设计图。\n沈听澜站在她身后，偶尔递上一杯咖啡。\n我把文件递给助理，让他逐页核对记录。'
    before+='\n桌上的打印机响了一声，助理取出最后一页，仔细检查了落款和日期，再把文件送往楼下。'
    after=before.replace('林晚正坐','我正坐')
    if not regression:after=after.replace('在她身后','在我身后')
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        current['brief'].update(target_chars=len(before),narrator_name='林晚')
        current['plan']['narrator_name']='林晚'
        current['plan']['chapters'][0]['target_chars']=len(before)
        source=store.revision(db,current,[dict(number=1,text=before,complete=True)],[],'fixture',True)
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content']);seen.append(task)
        if task in {'review','pov_review'}:
            changed='我正坐' in json.dumps(p['正文'],ensure_ascii=False)
            issue=dict(chapter=1,paragraph=2,quote='林晚正坐在工位上，专注地修改着设计图。',category='视角/称谓',
                defect_type=kind,reason='主角自称变成第三人称',suggestion='统一本段主角的人称，保留他人身份',certainty='clear',protected=False)
            return response(json.dumps(dict(issues=[] if changed else [issue],chapter_checks=coverage(p,not changed),
                verifications=[dict(issue_id=i['id'],status='resolved',preserved=True,no_regression=True,
                    quote='我正坐在工位上，专注地修改着设计图。') for i in p.get('待验证的原问题',[])])))
        if task=='issue_adjudicate':return response(json.dumps(dict(decisions=[dict(id=i['id'],disposition='confirmed',reason='明确主角第三人称自称',evidence=[dict(chapter=1,paragraph=2)]) for i in p['待核验指控']])))
        if task=='repair':
            return response(json.dumps(dict(patches=[dict(before='林晚正坐在工位上，专注地修改着设计图。\n沈听澜站在她身后，偶尔递上一杯咖啡。',
                after='我正坐在工位上，专注地修改着设计图。\n沈听澜站在'+('她' if regression else '我')+'身后，偶尔递上一杯咖啡。')],protected_change=False)))
        if task=='repair_check':return response(json.dumps(dict(unapproved_change=False,preservation_quote='我走进办公室。',
            request_checks=[dict(request_id=r['id'],status='resolved',preserved=True,no_regression=not regression,
                quote='我正坐在工位上，专注地修改着设计图。') for r in p['修订任务']])))
        if task=='extract':return response('{"facts":[]}')
        if task=='manuscript_audit':return response(json.dumps(current_audit(p)))
        if task=='history_adjudicate':return response(json.dumps(dict(issue_decisions=[dict(id=i['id'],status='resolved',preserved=True,no_regression=True,
            reason='当前正文人称一致',evidence=dict(chapter=1,paragraph=2)) for i in p['历史指控']])))
        raise AssertionError(task)
    gateway=Gateway(store,setup[1],transport);current=store.get('books',book['id'])
    job=store.create_job(book['id'],current['version'],'revise','审查并修复实际问题',
        dict(base_calls=40,hard_calls=60,base_tokens=600000,hard_tokens=1000000,hard_cost=None),
        'mixed-person-regression',snapshot(store.root,gateway.defaults()),workflow='review_revise_accept')
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        for _ in range(30):
            if store.get('jobs',job['id'])['status'] not in {'queued','running'}:break
            assert tick(store,engine)
    final=store.get('jobs',job['id'])
    assert final['status']==('revision_incomplete' if regression else 'candidate_ready'),final.get('error')
    assert store.get('revisions',final['revision'])['chapters'][0]['text']==(before if regression else after)
    assert ('repair_check' in seen) is not regression
    assert final['workflow_result']['acceptance']==('pending' if regression else 'passed')
    if regression:
        assert final['automatic_stop']['code']=='no_verified_progress' and not final.get('supplement_scope')
        assert final['failed_repairs']['1']['issues']
        assert seen.count('repair') == 1  # An entirely unproductive round stops before another attempt.


@pytest.mark.parametrize('paragraph,expected',[(1,'resolved'),(999,'uncertain')])
def test_same_version_disagreement_requires_fresh_independent_valid_evidence(setup,paragraph,expected):
    store,settings=setup
    def transport(profile,messages,output,json_mode,task):
        assert task=='verification_adjudicate'
        p=json.loads(messages[-1]['content'])
        return response(json.dumps(dict(verifications=[dict(id=r['id'],status='resolved',preserved=True,no_regression=True,
            reason='当前为外部表情观察，没有读取私心',evidence=dict(chapter=1,paragraph=paragraph)) for r in p['待核验']])))
    gateway,book,job=new_job(store,settings,transport,1)
    revision=dict(id='r',chapters=[dict(number=1,text='我看着他皱起眉头。')])
    job['repair_validations']=[dict(applied=True,chapter=1,after_hash=digest(revision['chapters'][0]['text']),
        report=dict(effective_issue_checks=[dict(issue_id='i',status='resolved',preserved=True)]))]
    targets=[dict(id='i',chapter=1,reason='他人内心越界')]
    rows=[dict(issue_id='i',chapter=1,status='unresolved',reason='疑似越界')]
    saved=deepcopy(rows)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        result=reconcile_verifications(Engine(store,gateway,saver),job,book,revision,targets,rows,'dispute')
    assert result[0]['status']==expected and rows==saved


def test_source_recheck_discovery_is_adjudicated_and_returned_to_repair_queue(setup):
    store,settings=setup
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content'])
        if task=='pov_review':return response(json.dumps(dict(issues=[dict(chapter=1,quote_paragraph=2,quote='他心想她会回来。',
            category='视角',defect_type='pov_leak',reason='直接读取私心',suggestion='删除无法获知的内心',certainty='clear',protected=False)],chapter_checks=[])))
        if task=='issue_adjudicate':return response(json.dumps(dict(decisions=[dict(id=i['id'],disposition='confirmed',reason='私人内心没有来源',
            evidence=[dict(chapter=1,paragraph=2)]) for i in p['待核验指控']])))
        raise AssertionError(task)
    gateway,book,job=new_job(store,settings,transport,1)
    revision=dict(id='r',chapters=[dict(number=1,text='我走出门。\n他心想她会回来。')])
    with SqliteSaver.from_conn_string(':memory:') as saver:
        checks,issues,adjudications=reconcile_coverage(Engine(store,gateway,saver),job,book,revision,[],[dict(chapter=1,pov='unchecked')],'sources')
    assert issues[0]['status']=='confirmed' and issues[0]['origin']=='model'
    assert adjudications[0]['valid'] and checks[0]['pov']=='unchecked'


def test_resumed_old_queue_rechecks_preferences_without_sending_a_rewrite(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings,lambda *args:pytest.fail('preference must not invoke writer'),1)
    issue=dict(id='old',chapter=1,status='confirmed',origin='model',category='重复',defect_type='replayed_event',
        quote='这场火葬场，才刚刚烧完。',reason='属于语言模板化。')
    revision=seed_repair(store,book,job,'我没有回头。\n这场火葬场，才刚刚烧完。',[issue])
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    latest=store.get('jobs',job['id'])
    assert latest['repair_queue']==[] and latest['issues'][0]['status']=='dismissed'
    assert store.get('books',book['id'])['candidate']==revision['id']


def test_literal_guards_reject_real_mixed_person_regression_and_invented_source():
    before='林晚正坐在工位上。\n沈听澜站在她身后。'
    assert pov_patch_guard(before,before.replace('林晚','我'),'林晚')
    assert not pov_patch_guard(before,before.replace('林晚','我').replace('她身后','我身后'),'林晚')
    assert pov_patch_guard('顾延州在办公室里摔手机。','听说顾延州在办公室里摔手机。')
    assert pov_patch_guard('听说顾延州在办公室里摔手机。','听说顾延州在办公室里摔手机。',source_baseline='顾延州在办公室里摔手机。')
    assert not pov_patch_guard('听说他搬家了。','听说他搬家了。')
    assert not pov_patch_guard('他对我说：“听说他搬家了。”','他对我说：“听说他搬家了。”')


@pytest.mark.parametrize('source,expected',[
    ('我看到新闻里说，公司资金链断裂。','unchecked'),
    ('他在采访里告诉我，自己想起了那段往事。','pass')])
def test_reported_source_must_support_private_memory_not_only_public_finances(source,expected):
    revision=dict(id='r',chapters=[dict(number=1,text='他想起苏曼说过的话。\n'+source)])
    row=dict(chapter=1,pov='pass',quote_paragraph=1,segments=[dict(start=1,end=2,source='reported',
        quote_paragraph=1,source_paragraph=2)])
    assert coverage_report(revision,dict(chapter_checks=[row]),[],True)[0]['pov']==expected


def test_model_suggestion_to_invent_a_source_cannot_become_the_actual_edit_task():
    issue=dict(id='i',category='视角',origin='model',suggestion='改为通过新闻或他人转述得知。',quote='他心想她会回来。')
    task=edit_requests([issue],'不得编造来源',1)[0]['instruction']
    assert issue['suggestion'] not in task and '不得添加新闻、听说、证人' in task
    author={**issue,'origin':'author','suggestion':'第1章使用原稿中的录音。'}
    assert '使用原稿中的录音' in edit_requests([author],'',1)[0]['instruction']


@pytest.mark.parametrize('whole_rewrite',[False,True])
def test_full_text_envelope_is_trimmed_only_when_substantial_original_prose_is_preserved(setup,whole_rewrite):
    store,settings=setup
    preserved='\n'.join(f'我核对第{i}份文件，把日期和落款逐项读给助理听，核对无误后放回对应的文件夹。' for i in range(16))
    before=preserved+'\n他心想她会回来。\n我走出门。'
    after=('我离开这座城市，走向自己的新生活。'*40 if whole_rewrite else before.replace('他心想她会回来。','我合上文件夹。'))
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content'])
        if task=='repair':return response(json.dumps(dict(patches=[dict(before=before,after=after)],protected_change=False)))
        if task=='repair_check':return response(json.dumps(dict(unapproved_change=False,preservation_quote='我走出门。',
            request_checks=[dict(request_id=r['id'],status='resolved',preserved=True,no_regression=True,quote='我合上文件夹。') for r in p['修订任务']])))
        raise AssertionError(task)
    gateway,book,job=new_job(store,settings,transport,1)
    source=seed_repair(store,book,job,before,[dict(id='i',chapter=1,category='视角',origin='model',status='confirmed',quote='他心想她会回来。',scope='paragraph')])
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    current=store.get('jobs',job['id']);candidate=store.projection(book['id'])['candidate']
    assert candidate['chapters'][0]['text']==(before if whole_rewrite else after)
    assert bool(current.get('failed_repairs')) is whole_rewrite
