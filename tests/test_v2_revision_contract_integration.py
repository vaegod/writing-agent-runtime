import json
import pytest
from test_v2_runtime import setup,new_job,supported_result,response
from agent_runtime.v2.primitives import digest
from agent_runtime.v2.job_service import JobService,DecisionCommand
from agent_runtime.v2.repair_brief import edit_requests
from agent_runtime.v2.response_contracts import ResponseContracts
from agent_runtime.v2.repair_brief import request_report,aggregate_checks


def test_batch_map_normalizes_only_the_complete_explicit_requested_ids():
    contract=ResponseContracts()
    response=dict(text=json.dumps({'c00':{'issues':[]},'c01':{'issues':[]}}),finish_reason='stop')
    payload={'独立故事':[{'case_id':'c00'},{'case_id':'c01'}]}
    parsed,changed=contract.parse(response,'review',payload)
    assert changed and parsed=={'issues':[{'case_id':'c00','issues':[]},{'case_id':'c01','issues':[]}]}
    with pytest.raises(ValueError):contract.parse(response,'review',{})
    with pytest.raises(ValueError):contract.parse(response,'review',{'独立故事':[{'case_id':'c00'},{'case_id':'c02'}]})


def test_repeated_retained_text_does_not_prove_an_individual_edit():
    text='我收好信。\n我收好信。\n我走出门。'
    requests=[dict(id='a',issue_id='i',instruction='修正台词')]
    proof=dict(unapproved_change=False,preservation_quote='我收好信。',
        request_checks=[dict(request_id='a',status='resolved',preserved=True,quote='我收好信。')])
    checks,report=aggregate_checks(requests,proof,text)
    assert checks[0]['preserved'] and checks[0]['status']=='uncertain'
    assert report[0]['status']=='uncertain'


def test_deferred_memory_refresh_only_reextracts_changed_chapter(setup):
    store,settings=setup
    gateway,b,old=new_job(store,settings,count=3)
    with store.tx() as db:
        book=store.get('books',b['id'],db)
        book['plan']=dict(chapters=[dict(number=i,goal='保留原有行动',target_chars=100) for i in (1,2,3)],
                         causal_checks=supported_result(3))
        book['memory_dirty']=True;book['memory_dirty_chapters']=[2]
        source=store.revision(db,book,[dict(number=i,text='我走进第%d间屋。'%i,complete=True) for i in (1,2,3)],complete=True)
    store.control(old['id'],'cancel')
    book=store.get('books',b['id'])
    job=store.create_job(b['id'],book['version'],'revise','核对原稿',
        {k:v for k,v in old['budget'].items() if k.startswith(('base_','hard_'))},'sparse-refresh',old['snapshot'])
    assert job['stage']=='extract' and job['extract_chapter']==2 and job['refresh_queue']==[2]
    assert store.get('revisions',job['revision'])['chapters']==source['chapters']


def test_recheck_already_applied_proof_does_not_repeat_patch_or_call(setup):
    store,settings=setup;old='我说：“旧台词。”';new='我说：“新台词。”'
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content'])
        return response(json.dumps(dict(unapproved_change=False,preservation_quote=new,
            request_checks=[dict(request_id=r['id'],status='resolved',preserved=True,quote=new) for r in p['修订任务']])))
    gateway,b,job=new_job(store,settings,transport,count=1)
    with store.tx() as db:
        book=store.get('books',b['id'],db)
        book['plan']=dict(chapters=[dict(number=1,goal='保持对话',target_chars=100)])
        source=store.revision(db,book,[dict(number=1,text=old,complete=True)],complete=True)
    issue=dict(id='author',chapter=1,origin='author',category='作者要求',status='confirmed',reason='修改旧台词')
    requests=edit_requests([issue],'修改旧台词',1)
    store.update_job(job['id'],kind='revise',stage='repair',instruction='修改旧台词',revision=source['id'],issues=[issue],local_review_scope=[1])
    gateway.call(job['id'],'saved-check','repair_check',dict(修改前=old,修改后=new,修订任务=requests,
        JSON_CONTRACT=dict(request_checks=[])),role='editor',json_mode=True)
    with store.tx() as db:
        book=store.get('books',b['id'],db)
        current=store.revision(db,book,[dict(number=1,text=new,complete=True)],complete=True)
    store.update_job(job['id'],status='candidate_ready',stage='finish',revision=current['id'],
        quality_report=dict(plan_hash=digest(book['plan']),requirements_hash=digest(book['brief'])),
        repair_validations=[dict(applied=True,chapter=1,after_hash=digest(new),report={})],
        pending_author_requests=[issue],pending_repair_checks=[dict(chapter=1,reason='作者要求尚未取得有效证据')])
    budget=store.get('jobs',job['id'])['budget'];calls=store.all('calls')
    result=JobService(store).decide(job['id'],DecisionCommand('recheck_saved_repair',book['version']))
    assert result['stage']=='review' and result['status']=='queued'
    assert result['pending_author_requests']==[] and result['pending_repair_checks']==[]
    assert store.get('books',book['id'])['candidate']==current['id']
    assert store.get('revisions',current['id'])['chapters'][0]['text']==new
    assert result['budget']==budget and store.all('calls')==calls


def test_offline_replay_never_overwrites_its_source_fixture(tmp_path):
    import shutil
    from pathlib import Path
    from agent_runtime.v2.review_repair_evaluation import replay_report
    root=Path(__file__).parents[1]
    folder=tmp_path/'evaluation/fixtures';folder.mkdir(parents=True)
    fixture=folder/'v2_revision_holdout.json'
    shutil.copy(root/'evaluation/fixtures/v2_revision_holdout.json',fixture)
    shutil.copy(root/'evaluation/fixtures/openmeva_review.jsonl',folder/'openmeva_review.jsonl')
    folder=tmp_path/'evaluation/review_repair';folder.mkdir()
    original=fixture.read_bytes()
    report=dict(mode='live',workflow_fixture='evaluation/fixtures/v2_revision_holdout.json',
        workflow_dataset_hash=digest(fixture.read_text(encoding='utf-8')),workflow=dict(results=[]))
    target=folder/'latest.json';target.write_text(json.dumps(report),encoding='utf-8')
    replay_report(tmp_path)
    assert fixture.read_bytes()==original
    assert 'pairs' in json.loads(fixture.read_text(encoding='utf-8'))
    assert 'scoring_replay' in json.loads(target.read_text(encoding='utf-8'))
