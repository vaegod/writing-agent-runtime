import json
import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from fastapi.testclient import TestClient
from test_v2_runtime import setup, new_job, response
from test_v2_bug_audit import seed_repair
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.store import Conflict
from agent_runtime.v2.api import create_app


def test_review_only_completes_without_repair_extraction_or_candidate_change(setup):
    store,settings=setup
    tasks=[]
    text='我走进病房。医生说现在还不能判断。'
    def transport(profile,messages,output,json_mode,task):
        tasks.append(task);p=json.loads(messages[-1]['content'])
        assert task in {'review','pov_review'}
        return response(json.dumps(dict(issues=[dict(chapter=1,paragraph=1,quote=text,category='因果',
            defect_type='contradiction',reason='需要进一步核对',suggestion='不要自动改写',certainty='clear',
            protected=False,related_evidence=[dict(chapter=1,paragraph=1,quote=text)])],
            chapter_checks=[],verifications=[])))
    gateway,b,old=new_job(store,settings,transport,count=1)
    source=seed_repair(store,b,old,text,[])
    store.update_job(old['id'],status='cancelled')
    with store.tx() as db:
        book=store.get('books',b['id'],db);book['memory_dirty']=True;store.put('books',b['id'],book,db)
    job=store.create_job(b['id'],book['version'],'review','只做整稿审查',
        {k:v for k,v in old['budget'].items() if k.startswith(('base_','hard_'))},
        'review-only-test',old['snapshot'])
    assert job['stage']=='review'
    with SqliteSaver.from_conn_string(str(store.folder/'review-only.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        engine.review(dict(job_id=job['id']))
        assert store.get('jobs',job['id'])['stage']=='finish'
        engine.finish(dict(job_id=job['id']))
    current=store.get('jobs',job['id'])
    assert current['status']=='completed' and current['audit_result']['issues']>0
    assert set(tasks)<= {'review','pov_review'}
    assert store.get('books',b['id'])['candidate']==source['id']
    assert store.get('revisions',source['id'])['chapters'][0]['text']==text
    assert store.get('books',b['id'])['accepted'] is None


def test_review_targets_bind_unique_source_quotes_and_participate_in_idempotency(setup):
    store,settings=setup
    gateway,b,old=new_job(store,settings,count=1)
    source=seed_repair(store,b,old,'旧的错误指控。',[])
    store.update_job(old['id'],status='cancelled')
    book=store.get('books',b['id'])
    new=store.edit(b['id'],book['version'],1,'我没有给她下诊断。')
    book=store.get('books',b['id'])
    request=dict(kind='review',expected_version=book['version'],instruction='全文审查',
        idempotency_key='review-target-test',verification_targets=[dict(chapter=1,
            source_revision=source['id'],quote='旧的错误指控。',reason='是否去掉医学定罪')])
    client=TestClient(create_app(store.root))
    result=client.post(f"/api/v2/books/{b['id']}/jobs",json=request)
    assert result.status_code==202
    job=store.get('jobs',result.json()['id'])
    assert job['revision']==new['id'] and job['stage']=='review'
    assert job['verification_targets'][0]['revision']==source['id']
    assert client.post(f"/api/v2/books/{b['id']}/jobs",json=request).json()['id']==job['id']
    changed=dict(request,verification_targets=[dict(request['verification_targets'][0],reason='另一任务')])
    assert client.post(f"/api/v2/books/{b['id']}/jobs",json=changed).status_code==409


def test_review_target_from_another_book_is_rejected_before_model_call(setup):
    store,settings=setup
    gateway,b,old=new_job(store,settings,count=1)
    source=seed_repair(store,b,old,'我走开。',[])
    store.update_job(old['id'],status='cancelled')
    other=store.create_book('另一本',dict(premise='另一个故事',chapter_count=1,target_chars=100))
    with store.tx() as db:
        other_source=store.revision(db,other,[dict(number=1,text='别人家的内容。',complete=True)],complete=True)
    book=store.get('books',b['id'])
    with pytest.raises(Conflict,match='不属于'):
        store.create_job(b['id'],book['version'],'review','全文审查',{},'other-source-test',old['snapshot'],
            verification_targets=[dict(chapter=1,source_revision=other_source['id'],quote='别人家的内容。',reason='错误引用')])
    assert store.all('calls')==[]
