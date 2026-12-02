import json
from copy import deepcopy
import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from fastapi.testclient import TestClient
from test_v2_runtime import setup, new_job, fake, response
from test_v2_bug_audit import seed_repair
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.context import ContextBuilder
from agent_runtime.v2.primitives import digest, Conflict
from agent_runtime.v2.repair_brief import edit_requests, request_report, aligned_task, sentences
from agent_runtime.v2.api import create_app
from agent_runtime.v2.repair_brief import aggregate_checks
from agent_runtime.v2.job_service import JobService, DecisionCommand


def test_author_requests_are_split_without_splitting_quoted_evidence_or_losing_shared_tasks():
    instruction='保留人物身份。\n1. 第1章修正录像。\n2. 第6、7章删除重复到场。第6章完成检查，第7章处理后果；修正“他说。然后说。”等台词。\n全文上限18000字。'
    issue=dict(id='a',origin='author',reason=instruction,suggestion=instruction)
    requests=edit_requests([issue],instruction,7)
    assert len(requests)==3
    assert any('第7章处理后果' in r['instruction'] for r in requests)
    assert any('“他说。然后说。”' in r['instruction'] for r in requests)
    assert not any('录像' in r['instruction'] for r in requests)
    assert len({r['id'] for r in requests})==3
    assert edit_requests([issue],instruction,7)==requests
    assert sentences('保留“他说。然后说。”；删掉重复。')==['保留“他说。然后说。”；','删掉重复。']


def test_generic_confirmation_cannot_certify_three_independent_edits():
    requests=[dict(id=str(i),issue_id='author',instruction=f'任务{i}') for i in range(3)]
    validation=dict(issue_checks=[dict(issue_id='author',status='resolved',preserved=True,quote='我收好报告。')])
    assert {r['status'] for r in request_report(requests,validation,'我收好报告。')}=={'uncertain'}
    validation['request_checks']=[dict(request_id='0',status='resolved',preserved=True,quote='我收好报告。')]
    statuses=[r['status'] for r in request_report(requests,validation,'我收好报告。')]
    assert statuses==['resolved','uncertain','uncertain']


@pytest.mark.parametrize('rows', [[],
    [dict(request_id='a',status='resolved',preserved=True,quote='不存在的原文')],
    [dict(request_id='a',status='resolved',preserved=False,quote='我走开。')],
    [dict(request_id='a',status='resolved',preserved=True,quote='我走开。')]*2])
def test_missing_false_and_duplicate_request_proof_remain_uncertain(rows):
    result=request_report([dict(id='a',issue_id='author',instruction='离开现场。')],dict(request_checks=rows),'我走开。')
    assert result[0]['status']=='uncertain'


def test_historical_ending_is_not_in_the_current_task_and_original_plan_is_untouched():
    old=dict(goal='诊断异常并强制送院',scene_tasks=[dict(after='强制治疗')],target_chars=1200)
    saved=deepcopy(old)
    aligned=aligned_task(7,old,[dict(id='a',instruction='只呈现有依据的检查结果。')])
    assert '强制治疗' not in json.dumps(aligned,ensure_ascii=False)
    assert '旧章节计划仅供' in aligned['plan_rule']
    assert old==saved


def test_repair_memory_drops_verbose_metadata_keeps_claim_status_and_excludes_future():
    text='我把钥匙交给乙。'
    chapters=[dict(number=i,text=text,complete=True) for i in range(1,4)]
    facts=[dict(id=f'f{i}',chapter=i,kind='item',quote=text,content=text,status='pending',
                event_mode='claim' if i==1 else 'occurrence',source_hash=digest(text),
                state_changes=[dict(entity='钥匙',attribute='holder',value='乙',value_kind='person',operation='set')],
                dependencies=[],extra_metadata='无关数据'*2000) for i in range(1,4)]
    plan=dict(narrator_name='甲',characters=[dict(name='甲'),dict(name='乙')],
              chapters=[dict(number=i,goal='旧场景',target_chars=100) for i in range(1,4)])
    job=dict(stage='repair',instruction='第2章核对钥匙去向。',snapshot=dict(profiles=dict(writer=dict(context_window=262144))))
    rev=dict(id='r',chapters=chapters,facts=facts)
    before=deepcopy(rev)
    result=ContextBuilder().build(job,dict(plan=plan,brief={}),rev,2)
    rows=result['分类故事状态']['character_speech']
    assert len(rows)==1 and rows[0]['chapter']==1
    assert rows[0]['event_mode']=='claim' and rows[0]['status']=='pending'
    assert 'state_changes' not in rows[0] and 'extra_metadata' not in rows[0]
    assert result['记忆选取']['budget_bytes']<=6000
    assert result['记忆选取']['used_bytes']<=6000
    assert rev==before


def test_local_repair_accepts_real_patch_and_preserves_other_chapters_and_issues(setup):
    store,settings=setup
    calls=[]
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        calls.append(task);p=json.loads(messages[-1]['content']);seen.append(p)
        if task=='repair':
            assert '旧章节计划（仅作参考）' in p
            assert 'scene_tasks' not in p['本章任务']
            assert 'replacement' not in p['JSON_CONTRACT']
            return response(json.dumps(dict(patches=[dict(before='旧台词',after='新台词',request_ids=[p['修订任务'][0]['id']])],protected_change=False)))
        if task=='repair_check':
            return response(json.dumps(dict(unapproved_change=False,preservation_quote='我说：“新台词。”',
                issue_checks=[dict(issue_id=i['id'],status='resolved',preserved=True,quote='我说：“新台词。”') for i in p['有效问题']],
                request_checks=[dict(request_id=i['id'],status='resolved',preserved=True,quote='我说：“新台词。”') for i in p['修订任务']],dependency_checks=[])))
        return fake(profile,messages,output,json_mode,task)
    gateway,b,old=new_job(store,settings,transport,count=2)
    with store.tx() as db:
        book=store.get('books',b['id'],db)
        book['plan']=dict(chapters=[dict(number=i,goal='保留旧台词',target_chars=100) for i in [1,2]])
        book['issues']=[dict(id='other',chapter=2,status='pending',reason='其他章节仍待检查')]
        source=store.revision(db,book,[dict(number=1,text='我说：“旧台词。”',complete=True),
                                     dict(number=2,text='我回到了家。',complete=True)],complete=True)
    store.update_job(old['id'],status='cancelled')
    book=store.get('books',b['id'])
    job=store.create_job(b['id'],book['version'],'revise','第1章把旧台词改成新台词。',
        {k:v for k,v in old['budget'].items() if k.startswith(('base_','hard_'))},'local-test-0001',
        old['snapshot'],chapter_scope=[1],review_mode='local')
    with SqliteSaver.from_conn_string(str(store.folder/'local.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        for _ in range(7):
            current=store.get('jobs',job['id'])
            if current['status'] in {'candidate_ready','revision_incomplete'}:break
            getattr(engine,current['stage'])(dict(job_id=job['id']))
    current=store.get('jobs',job['id'])
    assert calls==['repair','repair_check']
    assert current['quality_report']['scope']=='chapter_revision'
    assert current['quality_report']['verifications'][-1]['status']=='resolved'
    assert current['revision_result']['state']=='review_pending'
    result=store.get('revisions',current['revision'])
    assert result['chapters'][0]['text']=='我说：“新台词。”'
    assert result['chapters'][1]==source['chapters'][1]
    assert all(f['kind']=='source_excerpt' for f in result['facts'])
    assert store.get('books',b['id'])['memory_dirty_chapters']==[1]
    assert any(i['id']=='other' for i in store.get('books',b['id'])['issues'])
    assert store.get('books',b['id'])['accepted'] is None


def test_local_review_mode_is_explicit_and_bound_to_idempotency(setup):
    store,settings=setup
    gateway,b,old=new_job(store,settings,count=1)
    seed_repair(store,b,old,'我说：“旧台词。”',[])
    store.update_job(old['id'],status='cancelled')
    book=store.get('books',b['id'])
    client=TestClient(create_app(store.root))
    request=dict(expected_version=book['version'],kind='revise',instruction='修改台词',chapter_scope=[1],
                 review_mode='local',idempotency_key='local-idem-0001')
    first=client.post(f"/api/v2/books/{b['id']}/jobs",json=request)
    assert first.status_code==202
    replay=client.post(f"/api/v2/books/{b['id']}/jobs",json=request)
    assert replay.json()['id']==first.json()['id']
    changed=client.post(f"/api/v2/books/{b['id']}/jobs",json=dict(request,review_mode='full'))
    assert changed.status_code==409


def test_local_mode_requires_a_scoped_author_instruction(setup):
    store,settings=setup
    gateway,b,job=new_job(store,settings,count=1)
    with pytest.raises(ValueError,match='局部验收需要'):
        store.create_job(b['id'],0,'revise','',{},'bad-local-test',job['snapshot'],review_mode='local')


def test_known_task_ids_are_aggregated_without_promoting_missing_evidence():
    requests=[dict(id='a:x',issue_id='a',instruction='修正台词'),dict(id='a:y',issue_id='a',instruction='删除重复')]
    data=dict(unapproved_change=False,preservation_quote='我说：“新台词。”',
        issue_checks=[dict(issue_id='a:x',status='resolved',preserved=True,quote='我说：“新台词。”')],
        request_checks=[dict(request_id='a:y',status='resolved',preserved=True,quote='不存在的原文')])
    checks,details=aggregate_checks(requests,data,'我说：“新台词。”')
    assert len(checks)==1 and checks[0]['issue_id']=='a'
    assert checks[0]['status']=='uncertain' and checks[0]['preserved'] is True
    assert [r['status'] for r in details]==['resolved','uncertain']
    data['unapproved_change']=True
    assert aggregate_checks(requests,data,'我说：“新台词。”')[0][0]['preserved'] is False


@pytest.mark.parametrize('protected',[False,True])
def test_saved_repair_recheck_has_no_new_generation_and_keeps_unknown_tasks_pending(setup,protected):
    store,settings=setup
    oldtext='我说：“旧台词。”'
    newtext='我说：“新台词。”'
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content'])
        if task=='repair':return response(json.dumps(dict(patches=[dict(before=oldtext,after=newtext)],protected_change=protected)))
        return response(json.dumps(dict(unapproved_change=False,preservation_quote=newtext,
            request_checks=[dict(request_id=r['id'],status='resolved',preserved=True,
                quote=newtext if n==0 else '不存在的证据') for n,r in enumerate(p['修订任务'])])))
    gateway,b,old=new_job(store,settings,transport,count=1)
    source=seed_repair(store,b,old,oldtext,[])
    store.update_job(old['id'],status='cancelled')
    book=store.get('books',b['id'])
    instruction='第1章修正台词。删除重复。'
    job=store.create_job(b['id'],book['version'],'revise',instruction,
        {k:v for k,v in old['budget'].items() if k.startswith(('base_','hard_'))},
        'saved-local-test',old['snapshot'],chapter_scope=[1],review_mode='local')
    requests=edit_requests(job['issues'],instruction,1)
    op=f"{job['id']}:repair:1:1:{source['id']}"
    payload=dict(当前章节=dict(number=1,text=oldtext),修订任务=requests,JSON_CONTRACT=dict(patches=[]))
    gateway.call(job['id'],op+':json0','repair',payload,json_mode=True)
    check_payload=dict(修订任务=requests,JSON_CONTRACT=dict(request_checks=[]))
    gateway.call(job['id'],op+':validate:json0','repair_check',check_payload,role='editor',json_mode=True)
    book=store.get('books',b['id'])
    store.update_job(job['id'],status='revision_incomplete',stage='finish',
        quality_report=dict(plan_hash=digest(book['plan']),requirements_hash=digest(book['brief'])),
        unapplied_author_requests=job['issues'])
    saved_calls=deepcopy(store.all('calls'));budget=deepcopy(store.get('jobs',job['id'])['budget'])
    if protected:
        with pytest.raises(Conflict,match='核心改动'):
            JobService(store).decide(job['id'],DecisionCommand('recheck_saved_repair',book['version']))
        assert store.get('books',b['id'])['candidate']==source['id']
    else:
        result=JobService(store).decide(job['id'],DecisionCommand('recheck_saved_repair',book['version']))
        assert result['status']=='queued' and result['stage']=='extract'
        assert store.get('revisions',result['revision'])['chapters'][0]['text']==newtext
        assert result['pending_author_requests'] and result['pending_repair_checks']
        assert store.get('books',b['id'])['accepted'] is None
    assert store.all('calls')==saved_calls
    assert store.get('jobs',job['id'])['budget']==budget


def test_local_underlength_ends_with_saved_draft_and_does_not_relax_full_book_requirement(setup):
    store,settings=setup
    gateway,b,j=new_job(store,settings,count=1)
    source=seed_repair(store,b,j,'我说：“新台词。”',[])
    with store.tx() as db:
        book=store.get('books',b['id'],db)
        book['brief'].update(target_chars=100,max_total_chars=300,length_tolerance=0)
        book['quality_report']=dict(revision=source['id'])
        store.put('books',b['id'],book,db)
    store.update_job(j['id'],kind='revise',stage='finish',local_review_scope=[1],
        quality_report=dict(revision=source['id']))
    with SqliteSaver.from_conn_string(str(store.folder/'finish-local.sqlite')) as saver:
        Engine(store,gateway,saver).finish(dict(job_id=j['id']))
    result=store.get('jobs',j['id'])
    assert result['status']=='revision_incomplete' and result.get('error') is None
    assert result['length_pending']['status']=='under'
    assert result['revision_result']['state']=='incomplete'
    assert not store.get('revisions',result['revision'])['complete']
    assert store.get('books',b['id'])['brief']['target_chars']==100
    assert store.get('books',b['id'])['accepted'] is None


def test_default_length_target_allows_around_twelve_thousand():
    from agent_runtime.v2.api import Brief
    from agent_runtime.v2.control import length_report
    brief=Brief(premise='一次家庭反击').model_dump()
    book=dict(brief=brief,plan=dict(chapters=[dict(number=i,target_chars=1200) for i in range(1,11)]))
    chapters=[dict(number=i,text='字'*1100) for i in range(1,11)]
    report=length_report(dict(chapters=chapters),book)
    assert brief['length_tolerance']==.1
    assert report['status']=='within_range' and report['chapters']==[]


def test_length_settings_clear_only_length_failure_without_calls_or_body_changes(setup):
    store,settings=setup
    gateway,b,j=new_job(store,settings,count=1)
    text='我说：“新台词。”'+'字'*900+'。'
    source=seed_repair(store,b,j,text,[])
    with store.tx() as db:
        book=store.get('books',b['id'],db)
        book['brief'].update(target_chars=1000,max_total_chars=1500,length_tolerance=0)
        source=store.revision(db,book,source['chapters'],[],complete=False)
    store.update_job(j['id'],status='revision_incomplete',stage='finish',revision=source['id'],
        length_pending=dict(actual_chars=len(text),status='under'),
        pending_repair_checks=[dict(chapter=1,reason='文学仍待复核')])
    book=store.get('books',b['id'])
    budget=deepcopy(store.get('jobs',j['id'])['budget'])
    result=JobService(store).decide(j['id'],DecisionCommand('length_settings',book['version'],
        brief=dict(book['brief'],length_tolerance=.1)))
    after=store.get('revisions',result['revision'])
    assert after['chapters']==source['chapters'] and after['complete']
    assert result['status']=='candidate_ready' and result['revision_result']['state']=='review_pending'
    assert result['length_pending'] is None and result['pending_repair_checks']
    assert result['budget']==budget and store.all('calls')==[]
    assert store.get('books',b['id'])['accepted'] is None
    assert store.get('books',b['id'])['brief_history'][-1]['length_tolerance']==0
