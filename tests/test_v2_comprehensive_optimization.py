"""Behavioral regression for audit findings; no paid model requests."""
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from test_v2_runtime import setup, new_job, fake, response, supported_result
from agent_runtime.v2.api import create_app
from agent_runtime.v2.control import length_report, chars
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.maintenance import complete_rewrite
from agent_runtime.v2.quality import coverage_report
from agent_runtime.v2.store import Conflict, Store, digest
from agent_runtime.v2.story import memory, perspective
from agent_runtime.v2.worker import tick, cycle


def seed(store, settings, texts, transport=fake):
    gateway, book, job = new_job(store, settings, transport, count=len(texts))
    with store.tx() as db:
        book = store.get('books', book['id'], db)
        book['brief'].update(target_chars=1000, max_total_chars=1500, length_tolerance=0)
        book['plan'] = dict(title='原标题', lead='原导语', characters=[],
                            chapters=[dict(number=i+1, goal='读信后作出选择', target_chars=1000//len(texts))
                                      for i in range(len(texts))])
        book['title'] = '原标题'
        rev = store.revision(db, book, [dict(number=i+1,text=t,complete=True) for i,t in enumerate(texts)], complete=True)
    store.update_job(job['id'], kind='revise', stage='review', revision=rev['id'])
    return gateway, book, rev, store.get('jobs', job['id'])


def client_and_export(store, settings):
    gateway, book, rev, job = seed(store, settings, ['我决定回家。'])
    store.control(job['id'], 'cancel')
    store.adopt(book['id'], rev['id'], book['version'], author_override=True, override_reason='测试作者明确采纳完整候选')
    client = TestClient(create_app(store.root))
    book = store.get('books', book['id'])
    result = client.post(f"/api/v2/books/{book['id']}/exports", json=dict(expected_version=book['version']))
    assert result.status_code == 200
    return client, book, Path(result.json()['path']), rev


def rewrite_request(book):
    return dict(expected_version=book['version'], confirmation='重写', idempotency_key='comprehensive-rewrite')


@pytest.mark.parametrize('size,status', [(2000,'over'),(400,'under')])
def test_total_only_contract_creates_actionable_repairs(setup,size,status):
    store, settings = setup
    _, book, rev, _ = seed(store, settings, ['字'*(size-1)+'。'])
    report = length_report(rev, book)
    assert report['status'] == status and report['scope_feasible']
    assert report['chapters'][0]['target_chars'] == 1000
    assert report['upper'] == 1500


def test_one_character_below_global_minimum_still_gets_a_repair(setup):
    store,settings=setup
    _,book,rev,_=seed(store,settings,['字'*899])
    book['brief']['length_tolerance']=.1
    report=length_report(rev,book)
    assert report['status']=='under' and report['chapters'][0]['target_chars']==900


def test_author_total_tolerance_is_not_overridden_by_an_implicit_chapter_floor(setup):
    store,settings=setup
    _,book,rev,_=seed(store,settings,['字'*400])
    book['brief']['length_tolerance']=.5
    report=length_report(rev,book)
    assert report['scope_feasible'] and report['chapters'][0]['target_chars']==500


@pytest.mark.parametrize('changes',[
    dict(chapter_min_chars=500),
    dict(chapter_max_chars=800),
    dict(chapter_count=10,chapter_min_chars=2000,chapter_max_chars=2200),
    dict(chapter_count=10,chapter_min_chars=500,chapter_max_chars=600),
])
def test_api_rejects_incomplete_or_impossible_length_contract(setup,changes):
    store,_=setup
    client=TestClient(create_app(store.root))
    result=client.post('/api/v2/books',json=dict(brief=dict(premise='测试',**changes)))
    assert result.status_code==422
    assert store.all('books')==[]


def test_length_allocation_stays_within_author_chapter_limits(setup):
    store, settings = setup
    _, book, rev, _ = seed(store, settings, ['甲'*800, '乙'*800])
    book['brief'].update(target_chars=1000, chapter_min_chars=300, chapter_max_chars=600)
    book['plan']['chapters'][0]['target_chars']=900
    book['plan']['chapters'][1]['target_chars']=100
    actions=length_report(rev,book)['chapters']
    assert sum(c['target_chars'] for c in actions)==1000
    assert all(300<=c['target_chars']<=600 for c in actions)
    book['brief']['target_chars']=1400
    assert not length_report(rev,book)['scope_feasible']


def test_overlength_runs_through_repair_review_and_finish(setup):
    store, settings = setup
    revised='我读完了信。'+'字'*993+'。'
    assert chars(revised)==1000
    def transport(profile,messages,output,json_mode,task):
        payload=json.loads(messages[-1]['content'])
        if task in {'review','pov_review'}:
            return response(json.dumps(dict(issues=[],chapter_checks=[],verifications=[])))
        if task=='compression_plan':
            return response('{"segments":[],"protected_events":[]}')
        if task=='repair':
            return response(revised)
        if task=='repair_check':
            return response(json.dumps(dict(unapproved_change=False,preservation_quote='我读完了信。',
                issue_checks=[dict(issue_id=i['id'],status='resolved',quote='我读完了信。',preserved=True)
                              for i in payload['有效问题']])))
        return fake(profile,messages,output,json_mode,task)
    gateway, book, rev, job = seed(store,settings,['我读完了信。'+'旧'*1993+'。'],transport)
    engine=Engine(store,gateway,None)
    for _ in range(12):
        current=store.get('jobs',job['id'])
        getattr(engine,current['stage'])(dict(job_id=job['id']))
        if store.get('jobs',job['id'])['status']=='candidate_ready':
            break
    current=store.get('jobs',job['id'])
    assert current['status']=='candidate_ready'
    assert chars(store.get('revisions',current['revision'])['chapters'][0]['text'])==1000


def test_underlength_cannot_finish_with_only_a_review_record(setup):
    store,settings=setup
    gateway,book,rev,job=seed(store,settings,['短篇正文。'])
    with store.tx() as db:
        book=store.get('books',book['id'],db)
        book['quality_report']=dict(revision=rev['id'])
        store.put('books',book['id'],book,db)
    with pytest.raises(Conflict,match='篇幅'):
        Engine(store,gateway,None).finish(dict(job_id=job['id']))


def check_row(number,text):
    return dict(chapter=number,pov='pass',quote=text,reason='亲见',
                segments=[dict(start=1,end=1,source='direct',quote=text,source_quote=text)])


def test_general_review_preserves_ordinary_chapter_evidence(setup):
    store,settings=setup
    text='我看见桌上的信，决定回家。'
    def transport(profile,messages,output,json_mode,task):
        assert task=='review'
        p=json.loads(messages[-1]['content'])
        assert p['JSON_CONTRACT']['chapter_checks'][0]['segments']
        return response(json.dumps(dict(issues=[],chapter_checks=[check_row(1,text)])))
    gateway,book,rev,job=seed(store,settings,[text],transport)
    Engine(store,gateway,None).review(dict(job_id=job['id']))
    coverage=store.get('books',book['id'])['quality_report']['coverage']
    assert coverage[0]['pov']=='pass'
    assert store.get('jobs',job['id'])['budget']['calls']==1


def test_specialist_only_replaces_its_own_chapter_check(setup):
    store,settings=setup
    texts=['我看见桌上的信。','他心里想，这次不能退让。我看见他抬起头。']
    def transport(profile,messages,output,json_mode,task):
        if task=='review':
            return response(json.dumps(dict(issues=[],chapter_checks=[check_row(i+1,t) for i,t in enumerate(texts)])))
        assert task=='pov_review'
        return response(json.dumps(dict(issues=[],chapter_checks=[dict(chapter=2,pov='uncertain',quote=texts[1],reason='无法判断')])))
    gateway,book,rev,job=seed(store,settings,texts,transport)
    Engine(store,gateway,None).review(dict(job_id=job['id']))
    coverage=store.get('books',book['id'])['quality_report']['coverage']
    assert [r['pov'] for r in coverage]==['pass','uncertain']


@pytest.mark.parametrize('status',['author_confirmed','rejected','character_speech'])
def test_dependency_change_allows_fresh_fact_without_inheriting_trust(setup,status):
    store,settings=setup
    quote='乙打开了门。'
    def transport(*args):
        return response(json.dumps(dict(facts=[dict(kind='event',content='乙打开门',quote=quote,depends_on=[1],event_mode='occurrence')])))
    gateway,book,rev,job=seed(store,settings,['我把钥匙交给乙。',quote],transport)
    old=dict(kind='event',content='旧判断',quote=quote,chapter=2,paragraph=1,status=status,
             source_hash=digest(quote),dependencies=[dict(chapter=1,hash=digest('我收回了钥匙。'))])
    with store.tx() as db:
        book=store.get('books',book['id'],db)
        rev=store.revision(db,book,rev['chapters'],[old],complete=True)
    store.update_job(job['id'],stage='extract',extract_chapter=2,revision=rev['id'])
    Engine(store,gateway,None).extract(dict(job_id=job['id']))
    current=store.get('revisions',store.get('jobs',job['id'])['revision'])
    assert len(current['facts'])==1 and current['facts'][0]['status']=='pending'
    assert memory(current,book['plan'])['event'][0]['content']=='乙打开门'
    assert store.get('revisions',rev['id'])['facts']==[old]


def test_confirmed_future_facts_do_not_leak_into_earlier_chapter_repair(setup):
    store,settings=setup
    gateway,book,rev,job=seed(store,settings,['我开门。','我回家。'])
    rev['facts']=[dict(chapter=2,status='author_confirmed',kind='event',content='已回家',
                       quote='我回家。',source_hash=digest('我回家。'))]
    context=Engine(store,gateway,None).context(job,book,rev,1)
    assert context['故事事实']==[] and context['分类故事状态']['event']==[]


def test_editing_earlier_chapter_refreshes_downstream_memory_before_review(setup):
    store,settings=setup
    _,book,rev,job=seed(store,settings,['我付了钱。','乙收到钱。','乙开门。'])
    store.update_job(job['id'],status='paused')
    store.edit(book['id'],book['version'],1,'我没有付钱。')
    current=store.get('jobs',job['id'])
    assert current['refresh_queue']==[1,2,3]
    assert current['stage']=='extract' and current['refresh_after']=='review'


def test_fact_decision_does_not_leave_partial_scene_bound_to_old_version(setup):
    store,settings=setup
    _,book,rev,job=seed(store,settings,['我打开了门。'])
    with store.tx() as db:
        book=store.get('books',book['id'],db)
        rev=store.revision(db,book,rev['chapters'],[dict(kind='event',chapter=1,quote='我打开了门。',
            content='开门',status='pending',source_hash=digest('我打开了门。'))])
    prefix='已完成的场景片段。'
    store.update_job(job['id'],status='paused',stage='write',revision=rev['id'],
                     writing_state=dict(operation='old-version',text=prefix,next_unit=1))
    client=TestClient(create_app(store.root))
    result=client.post(f"/api/v2/books/{book['id']}/facts",
                       json=dict(expected_version=book['version'],index=0,status='author_confirmed'))
    assert result.status_code==200
    current=store.get('jobs',job['id'])
    assert current['writing_state'] is None
    assert current['fragment_history'][0]['text']==prefix
    assert current['revision']==result.json()['id']


@pytest.mark.parametrize('status',['paused','recoverable_error','waiting_author','running','queued'])
def test_force_export_uses_execution_status_not_task_lifetime(setup,status):
    store,settings=setup
    _,book,rev,job=seed(store,settings,['我决定回家。'])
    store.update_job(job['id'],status=status)
    client=TestClient(create_app(store.root))
    result=client.post(f"/api/v2/books/{book['id']}/exports/force",json=dict(expected_version=book['version']))
    assert result.status_code==(409 if status in {'queued','running'} else 200)
    assert store.get('jobs',job['id'])['status']==status
    assert store.get('books',book['id'])['accepted'] is None


def test_discard_restores_title_and_lead_to_formal_revision(setup):
    store,settings=setup
    _,book,rev,job=seed(store,settings,['我决定回家。'])
    store.control(job['id'],'cancel')
    store.adopt(book['id'],rev['id'],book['version'], author_override=True, override_reason='测试作者明确采纳完整候选')
    book=store.get('books',book['id'])
    store.metadata(book['id'],book['version'],'候选标题','候选导语')
    book=store.get('books',book['id'])
    client=TestClient(create_app(store.root))
    result=client.post(f"/api/v2/books/{book['id']}/proposals/{book['candidate']}/discard",
                       json=dict(expected_version=book['version']))
    assert result.status_code==200
    book=store.get('books',book['id'])
    assert book['title']==rev['title'] and book['plan']['lead']==rev['lead']
    assert book['candidate']==book['accepted']==rev['id']


def test_rewrite_removes_registered_exports_but_preserves_unrelated_files(setup):
    store,settings=setup
    client,book,path,rev=client_and_export(store,settings)
    author_file=path.parent/'作者笔记.md'
    author_file.write_text('手动笔记',encoding='utf-8')
    result=client.post(f"/api/v2/books/{book['id']}/rewrite",json=rewrite_request(book))
    assert result.status_code==202, result.text
    assert not path.exists() and author_file.read_text(encoding='utf-8')=='手动笔记'
    assert store.setting(f"export:{book['id']}") is None
    assert result.json()['job']['rewrite_cleanup']['state']=='done'


def test_rewrite_preserves_external_edit_and_drops_stale_registration(setup):
    store,settings=setup
    client,book,path,rev=client_and_export(store,settings)
    path.write_text('作者刚刚手动修改',encoding='utf-8')
    result=client.post(f"/api/v2/books/{book['id']}/rewrite",json=rewrite_request(book))
    assert result.status_code==202
    assert path.read_text(encoding='utf-8')=='作者刚刚手动修改'
    assert str(path.resolve()) in result.json()['job']['rewrite_cleanup']['preserved']
    assert store.setting(f"export:{book['id']}") is None


def test_rewrite_failure_is_resumable_and_cannot_run_early(setup,monkeypatch):
    store,settings=setup
    client,book,path,rev=client_and_export(store,settings)
    actual=client.app.state.store.purge_checkpoints
    monkeypatch.setattr(client.app.state.store,'purge_checkpoints',lambda ids: (_ for _ in ()).throw(sqlite3.OperationalError('simulated')))
    first=client.post(f"/api/v2/books/{book['id']}/rewrite",json=rewrite_request(book))
    assert first.status_code==409 and path.exists()
    job=store.all('jobs')[0]
    assert job['status']=='cleanup_error' and store.claim(job['id']) is None
    assert job['budget']['calls']==0
    with pytest.raises(Conflict):
        store.control(job['id'],'cancel')
    with pytest.raises(Conflict):
        store.metadata(book['id'],store.get('books',book['id'])['version'],'不能抢改','')
    monkeypatch.setattr(client.app.state.store,'purge_checkpoints',actual)
    second=client.post(f"/api/v2/books/{book['id']}/rewrite",json=rewrite_request(book))
    assert second.status_code==202 and second.json()['reused'] is True
    assert second.json()['job']['id']==job['id'] and not path.exists()
    assert second.json()['job']['status']=='queued'


def test_worker_resumes_pending_cleanup_from_saved_manifest(setup):
    store,settings=setup
    client,book,path,rev=client_and_export(store,settings)
    gateway=client.app.state.store
    from agent_runtime.v2.gateway import Gateway, snapshot
    profiles=Gateway(store,settings,fake).defaults()
    budget=dict(base_calls=40,hard_calls=None,base_tokens=1000000,hard_tokens=None,hard_cost=None)
    _,job,_=store.reset_for_rewrite(book['id'],book['version'],'重写',budget,'worker-rewrite-idem',snapshot(store.root,profiles))
    restarted=Store(store.root)
    engine=SimpleNamespace(gateway=SimpleNamespace(settings=settings))
    assert tick(restarted,engine)
    assert restarted.get('jobs',job['id'])['status']=='queued'
    assert not path.exists()


def test_rewrite_cleanup_checks_for_edits_after_manifest_capture(setup):
    store,settings=setup
    client,book,path,rev=client_and_export(store,settings)
    from agent_runtime.v2.gateway import Gateway, snapshot
    profiles=Gateway(store,settings,fake).defaults()
    budget=dict(base_calls=40,hard_calls=None,base_tokens=1000000,hard_tokens=None,hard_cost=None)
    _,job,_=store.reset_for_rewrite(book['id'],book['version'],'重写',budget,'changed-file-idem',snapshot(store.root,profiles))
    path.write_text('清理前发生的外部修改',encoding='utf-8')
    completed=complete_rewrite(store,settings,job['id'])
    assert path.read_text(encoding='utf-8')=='清理前发生的外部修改'
    assert str(path.resolve()) in completed['rewrite_cleanup']['preserved']


def test_cleanup_can_resume_after_a_file_was_already_deleted(setup,monkeypatch):
    store,settings=setup
    client,book,path,_=client_and_export(store,settings)
    extra=path.parent/'候选稿_未采纳_test.md'
    extra.write_text('旧候选',encoding='utf-8')
    store.save_setting(f"force-export:{book['id']}:test",dict(path=str(extra),hash=digest('旧候选')))
    original=Path.unlink
    def fail_second(target,*args,**kwargs):
        if target==extra:
            raise PermissionError('暂时占用')
        return original(target,*args,**kwargs)
    monkeypatch.setattr(Path,'unlink',fail_second)
    first=client.post(f"/api/v2/books/{book['id']}/rewrite",json=rewrite_request(book))
    assert first.status_code==409 and not path.exists() and extra.exists()
    monkeypatch.setattr(Path,'unlink',original)
    second=client.post(f"/api/v2/books/{book['id']}/rewrite",json=rewrite_request(book))
    assert second.status_code==202 and not extra.exists()
    assert store.setting(f"force-export:{book['id']}:test") is None


def test_cleanup_never_deletes_registered_paths_outside_story_root(setup,tmp_path):
    store,settings=setup
    client,book,path,_=client_and_export(store,settings)
    outside=store.root/'作者的其他文件.md'
    outside.write_text('保留',encoding='utf-8')
    store.save_setting(f"force-export:{book['id']}:outside",dict(path=str(outside),hash=digest('保留')))
    result=client.post(f"/api/v2/books/{book['id']}/rewrite",json=rewrite_request(book))
    assert result.status_code==202
    assert outside.read_text(encoding='utf-8')=='保留'


def test_read_polling_does_not_wait_for_an_existing_writer(setup):
    store,settings=setup
    _,book,rev,job=seed(store,settings,['我决定回家。'])
    with store.tx() as writer:
        changed=dict(book,title='未提交的标题')
        store.put('books',book['id'],changed,writer)
        assert store.get('books',book['id'])['title']=='原标题'
        assert len(store.all('jobs'))==1
        assert store.events(job['id'])


def test_outline_checkpoint_fault_is_a_recoverable_job_error(setup):
    store,settings=setup
    _,book,rev,job=seed(store,settings,['我决定回家。'])
    store.update_job(job['id'],status='waiting_author',stage='approve')
    graph=SimpleNamespace(get_state=lambda config: (_ for _ in ()).throw(sqlite3.OperationalError('fault')))
    assert tick(store,SimpleNamespace(graph=graph))
    assert store.get('jobs',job['id'])['status']=='recoverable_error'


def test_worker_database_fault_backs_off_and_health_recovers(setup,monkeypatch):
    store,settings=setup
    waits=[]
    stop=SimpleNamespace(wait=lambda value:waits.append(value))
    health={}
    original=store.scheduled_jobs
    monkeypatch.setattr(store,'scheduled_jobs',lambda: (_ for _ in ()).throw(sqlite3.OperationalError('secret-data')))
    assert cycle(store,None,stop,health)
    assert waits==[2] and 'OperationalError' in health['error'] and 'secret-data' not in health['error']
    monkeypatch.setattr(store,'scheduled_jobs',original)
    assert cycle(store,None,stop,health)
    assert 'error' not in health and waits[-1]==.5


def test_third_person_write_prompt_respects_author_choice(setup):
    store,settings=setup
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        payload=json.loads(messages[-1]['content'])
        assert task=='write'
        seen.append(payload['任务'])
        return response('林晚读完了信，终于决定离开。')
    gateway,book,job=new_job(store,settings,transport,count=1)
    with store.tx() as db:
        book=store.get('books',book['id'],db)
        book['brief']['pov']='第三人称有限视角'
        book['plan']=dict(causal_checks=supported_result(),chapters=[dict(number=1,goal='读信',target_chars=100)])
        store.put('books',book['id'],book,db)
    store.update_job(job['id'],stage='write')
    Engine(store,gateway,None).write(dict(job_id=job['id']))
    assert '使用作者指定的第三人称有限视角' in seen[0]
    assert '第一人称只写我的亲见' not in seen[0]


def test_third_person_coverage_does_not_require_first_person_verbs():
    text='林晚读完了信，决定离开。'
    rev=dict(id='r',chapters=[dict(number=1,text=text)])
    row=check_row(1,text)
    assert coverage_report(rev,dict(chapter_checks=[row]),[],True,first_person=False)[0]['pov']=='pass'


def test_later_scene_is_measured_without_chapter_prefix(setup):
    store,settings=setup
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        assert task=='write', 'Correctly sized second scene must not trigger a length-repair call'
        seen.append(task)
        return response(('我读第一页。' if len(seen)==1 else '我读第二页。')+
                        ('甲' if len(seen)==1 else '乙')*993+'。')
    gateway,book,job=new_job(store,settings,transport,count=1)
    with store.tx() as db:
        book=store.get('books',book['id'],db)
        book['brief'].update(target_chars=2000,scene_chars=1000)
        book['plan']=dict(causal_checks=supported_result(),chapters=[dict(number=1,goal='逐步读信',target_chars=2000,scenes=['第一页','第二页'])])
        store.put('books',book['id'],book,db)
    store.update_job(job['id'],stage='write')
    engine=Engine(store,gateway,None)
    engine.write(dict(job_id=job['id']))
    engine.write(dict(job_id=job['id']))
    assert seen==['write','write']
    assert store.get('jobs',job['id'])['stage']=='extract'
