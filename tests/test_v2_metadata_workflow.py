import json
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from test_v2_runtime import setup, response
from test_v2_editorial_acceptance import prepared
from test_v2_normal_workflow import current_audit, coverage
from agent_runtime.v2.api import create_app
from agent_runtime.v2.gateway import Gateway
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.worker import tick
from agent_runtime.v2.editorial import acceptance_state


@pytest.mark.parametrize('mode',['valid','invalid_evidence','author_locked'])
def test_normal_worker_corrects_confirmed_header_facts_without_editing_body_or_inventing_acceptance(setup,mode):
    store,book,old=prepared(setup)
    before='离婚当天，前夫求我复合';after='离婚三年后，前夫求我复合'
    text='三年后，我坐在办公室里，签下新的聘书。\n我拒绝了前夫的复合请求。'
    with store.tx() as db:
        b=store.get('books',book['id'],db)
        b['title']=before;b['plan']['title']=before;b['plan']['lead']='三年后，我拒绝了复合。'
        b['brief']['target_chars']=len(text.replace('\n',''))
        source=store.revision(db,b,[dict(number=1,text=text,complete=True)],[],'fixture',True)
    calls=[]
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content']);calls.append(task)
        if task in {'review','pov_review'}:
            issue=dict(target='title',chapter=0,paragraph=1,quote=before,category='因果',defect_type='contradiction',
                reason='标题当天与正文明确三年后互相冲突',related_evidence=[dict(chapter=1,quote=text.splitlines()[0])],
                certainty='clear',protected=False)
            return response(json.dumps(dict(issues=[issue] if p.get('稿件标题')==before else [],chapter_checks=coverage(p),
                verifications=[dict(issue_id=i['id'],chapter=0,field='title',status='resolved',preserved=True,no_regression=True,
                    reason='当前标题和正文均为三年后') for i in p.get('待验证的原问题',[])])))
        if task=='issue_adjudicate':
            return response(json.dumps(dict(decisions=[dict(id=i['id'],disposition='confirmed',reason='两处明确的时间冲突',
                evidence=[dict(chapter=0,field='title'),dict(chapter=1,paragraph=1)]) for i in p['待核验指控']])))
        if task=='metadata_repair':
            assert '不得另写导语、标题' not in messages[0]['content']
            return response(json.dumps(dict(changes=[dict(field='title',before=p['稿件标题'],after=after)])))
        if task=='metadata_check':
            return response(json.dumps(dict(unapproved_change=False,checks=[dict(id=i['id'],status='resolved',
                preserved=True,no_regression=True,reason='保留原有事件和结局，仅纠正时间',
                evidence=[dict(chapter=1,paragraph=999 if mode=='invalid_evidence' else 1)]) for i in p['修订任务']])))
        if task=='manuscript_audit':return response(json.dumps(current_audit(p)))
        if task=='history_adjudicate':
            return response(json.dumps(dict(issue_decisions=[dict(id=i['id'],status='resolved',preserved=True,no_regression=True,
                reason='正文时间和当前标题一致',evidence=dict(chapter=1,paragraph=1)) for i in p['历史指控']])))
        raise AssertionError(task)
    client=TestClient(create_app(store.root));b=store.get('books',book['id'])
    instruction='核对并修复有依据的事实冲突'+('，标题保持不变' if mode=='author_locked' else '')
    reply=client.post(f"/api/v2/books/{book['id']}/jobs",json=dict(expected_version=b['version'],kind='revise',
        workflow='review_revise_accept',instruction=instruction,idempotency_key='metadata-test-'+mode,
        budget=dict(base_calls=40,hard_calls=60,base_tokens=500000,hard_tokens=1000000)))
    assert reply.status_code==202,reply.text
    job=reply.json();gateway=Gateway(store,setup[1],transport)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        for _ in range(25):
            if store.get('jobs',job['id'])['status'] not in {'queued','running'}:break
            tick(store,engine)
    current=store.get('books',book['id']);rev=store.get('revisions',current['candidate']);final=store.get('jobs',job['id'])
    assert rev['chapters']==source['chapters'] and rev['hash']==source['hash']
    assert current['accepted'] is None
    if mode=='valid':
        assert rev['title']==after and final['workflow_result']['metadata_changed']==['title']
        assert acceptance_state(current,rev)['state']=='passed'
        assert current['editorial_acceptance']['origin']=='automatic_manuscript_review'
    else:
        assert rev['title']==before and final['status']=='revision_incomplete'
        assert acceptance_state(current,rev)['state']!='passed'
    assert ('metadata_repair' in calls)==(mode!='author_locked')
