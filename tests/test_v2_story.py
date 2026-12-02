from langgraph.checkpoint.sqlite import SqliteSaver
from test_v2_runtime import setup, new_job, fake, response
import json
import pytest
from agent_runtime.v2.story import scenes, memory, fact_fields, impact, valid_fact
from agent_runtime.v2.engine import Engine, normalize_plan
from agent_runtime.v2.quality import impact_report
from agent_runtime.v2.store import digest


def test_scene_budgets_and_backward_compatibility():
    plan=normalize_plan(dict(chapters=[dict(goal='选择',target_chars=301,
        scene_tasks=[dict(event='读信',before='误会',after='知道来由',weight=2),dict(event='回信',weight=1)])]),
        dict(chapter_count=1,target_chars=301))
    tasks=plan['chapters'][0]['scene_tasks']
    assert sum(s['target_chars'] for s in tasks)==301
    assert tasks[0]['target_chars']>tasks[1]['target_chars']
    assert tasks[0]['after']=='知道来由'
    old=dict(number=1,goal='离开',target_chars=300,scenes=['争论','离开'])
    assert [s['event'] for s in scenes(old)]==['争论','离开']


def test_extreme_chapter_weights_never_create_zero_or_negative_targets():
    plan=normalize_plan(dict(chapters=[dict(goal='主事件',target_chars=1000000)]+[dict(goal='承接',target_chars=1) for _ in range(49)]),
        dict(chapter_count=50,target_chars=100))
    targets=[c['target_chars'] for c in plan['chapters']]
    assert min(targets)>=1
    assert sum(targets)==100


def test_old_report_memory_binding_uses_saved_source_revision(setup):
    store,settings=setup
    gateway,b,j=new_job(store,settings,count=1)
    with store.tx() as db:
        b=store.get('books',b['id'],db)
        rev=store.revision(db,b,[dict(number=1,text='我走出了门。',complete=True)],complete=True)
        b['quality_report']=dict(revision=rev['id'],content_hash=rev['hash'],requirements_hash=digest(b['brief']),plan_hash=digest(b['plan']))
        store.put('books',b['id'],b,db)
    assert not store.projection(b['id'])['book']['quality_report']['stale']


def test_memory_invalidates_transitive_evidence_and_separates_speech():
    chapters=[dict(number=1,text='我付了五百元。'),dict(number=2,text='他以为我付了两千元。')]
    f=dict(chapter=2,source_hash=digest(chapters[1]['text']),kind='event',status='character_speech',
           content='他声称我付两千元',quote=chapters[1]['text'],dependencies=[dict(chapter=1,hash=digest(chapters[0]['text']))])
    rev=dict(chapters=chapters,facts=[f])
    assert memory(rev,{})['event']==[]
    assert memory(rev,{})['character_speech']==[f]
    chapters[0]['text']='我没有付钱。'
    assert not valid_fact(f,chapters)
    assert memory(rev,{})['character_speech']==[]


def test_extraction_cannot_inject_confirmation_or_fake_person():
    rev=dict(chapters=[dict(number=1,text='旧章'),dict(number=2,text='新章')])
    f=fact_fields(dict(kind='knowledge',quote='新章',content='获知',status='author_confirmed',
                       entities=['林晚','不存在'],depends_on=[1,2,99,'1'],learned_via='弟弟转述'),2,rev,dict(characters=[dict(name='林晚')]))
    assert 'status' not in f
    assert len(f['entity_ids'])==1
    assert f['dependencies']==[dict(chapter=1,hash=digest('旧章'))]
    assert f['learned_via']=='弟弟转述'


def test_impact_does_not_rewrite_downstream_or_accept_uncited_checks():
    old=dict(chapters=[dict(number=1,text='旧'),dict(number=2,text='后文')])
    new=[dict(number=1,text='新'),dict(number=2,text='后文')]
    pending=impact(old,new)
    assert pending[0]['chapter']==2
    assert new[1]['text']=='后文'
    rev=dict(id='new',chapters=new,impacts=pending)
    assert impact_report(rev,{})[0]['status']=='unchecked'
    assert impact_report(rev,dict(dependency_checks=[dict(chapter=2,status='pass',quote='不存在')]))[0]['status']=='unchecked'


def test_store_edit_marks_downstream_and_excludes_invalid_memory(setup):
    store,settings=setup
    gateway,b,j=new_job(store,settings,count=2)
    store.update_job(j['id'],status='cancelled')
    with store.tx() as db:
        b=store.get('books',b['id'],db)
        old=store.revision(db,b,[dict(number=1,text='我付了五百元。',complete=True),dict(number=2,text='弟弟知道了。',complete=True)],
            [dict(kind='knowledge',chapter=2,source_hash=digest('弟弟知道了。'),dependencies=[dict(chapter=1,hash=digest('我付了五百元。'))],status='pending',content='知道付款',quote='弟弟知道了。')],complete=True)
    revision=store.edit(b['id'],b['version'],1,'我没有付钱。')
    assert revision['chapters'][1]['text']==old['chapters'][1]['text']
    view=store.projection(b['id'])
    assert view['candidate']['facts'][0]['stale']
    assert view['story_state']['knowledge']==[]
    assert view['candidate']['impacts'][0]['chapter']==2
    assert view['book']['memory_dirty']


def test_write_scope_does_not_load_full_delivery_templates(setup):
    store,settings=setup
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        if task=='write':
            seen.append(json.loads(messages[-1]['content']))
            system=messages[0]['content']
            assert '## 三段导语公式' not in system
            assert '## 标题模板' not in system
            # The current project intentionally follows the primary Skill's
            # original writing defaults; delivery wording is allowed here.
            assert '按大纲生成完整正文' in system
            return response(('故事情节。'*50 if len(seen)==1 else '我把信收好，走出了门。')+'\n<CHAPTER_END>')
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=2)
    with SqliteSaver.from_conn_string(str(store.folder/'scope.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        engine.plan(dict(job_id=j['id']))
        store.update_job(j['id'],stage='write',status='queued')
        engine.write(dict(job_id=j['id']))
    assert len(seen)==1
    assert 'chapters' not in seen[0]['大纲']
    assert 'target_chars' not in seen[0]['作者要求']
    assert '约100字' in seen[0]['任务']
    assert store.get('jobs',j['id'])['stage']=='extract'


def test_cutover_flag_prevents_legacy_mutations(tmp_path):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from agent_runtime.api import create_app
    (tmp_path/'.agent_v2').mkdir()
    (tmp_path/'.agent_v2/v2-default.enabled').write_text('enabled')
    service=SimpleNamespace(settings=SimpleNamespace(workspace_root=tmp_path))
    client=TestClient(create_app(service))
    assert client.post('/api/runs',json={}).status_code==410
    assert client.get('/missing').status_code==404


@pytest.mark.parametrize('text',['我推开门。','1\n我推开门。'])
def test_complete_provider_stop_does_not_repeat_chapter_for_marker(setup,text):
    store,settings=setup
    def transport(*args):
        return response(text) if args[-1]=='write' else fake(*args)
    gateway,b,j=new_job(store,settings,transport,count=1)
    with SqliteSaver.from_conn_string(str(store.folder/'stop.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        engine.plan(dict(job_id=j['id']))
        store.update_job(j['id'],stage='write',status='queued')
        engine.write(dict(job_id=j['id']))
    job=store.get('jobs',j['id'])
    assert job['budget']['calls']==2
    assert store.get('revisions',job['revision'])['chapters'][0]['text']=='我推开门。'


def test_cancelled_late_response_never_advances_candidate(setup):
    store,settings=setup
    gateway,b,j=new_job(store,settings,count=1)
    store.update_job(j['id'],status='running')
    store.control(j['id'],'cancel')
    result=store.node_commit(j['id'],'late',lambda *a: pytest.fail('late mutation applied'))
    assert result['response_retained']
    assert store.get('books',b['id'])['candidate'] is None
    assert store.get('jobs',j['id'])['status']=='cancelled'


def test_whole_chapter_repair_uses_plain_text_and_server_bound_revision(setup):
    store,settings=setup
    def transport(profile,messages,output,json_mode,task):
        assert task=='repair' and not json_mode
        payload=json.loads(messages[-1]['content'])
        assert 'JSON_CONTRACT' not in payload
        assert 'OUTPUT_CONTRACT' in payload
        return response('我收起账本，弟弟把五百元放在柜台上。我们约好月底再结清余款。\nCHAPTER_END')
    gateway,b,j=new_job(store,settings,transport,count=1)
    with store.tx() as db:
        b=store.get('books',b['id'],db)
        b['plan']=dict(chapters=[dict(number=1,goal='明确付款',target_chars=100)])
        r=store.revision(db,b,[dict(number=1,text='我点点头。',complete=True)],complete=True)
    store.update_job(j['id'],stage='repair',revision=r['id'],round=1,repair_queue=[1],
        issues=[dict(id='short',chapter=1,category='篇幅',status='confirmed',reason='过短')])
    with SqliteSaver.from_conn_string(str(store.folder/'plain.sqlite')) as saver:
        Engine(store,gateway,saver).repair(dict(job_id=j['id']))
    job=store.get('jobs',j['id'])
    assert job['stage']=='extract'
    assert store.get('revisions',job['revision'])['chapters'][0]['text'].startswith('我收起账本')
