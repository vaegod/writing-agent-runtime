import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, fake, new_job, response
from agent_runtime.v2.store import Store, Conflict
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.engine import collapse_loops, generation_loop, strip_prefix_replay, tail_after_anchor, bounded_paragraphs
from agent_runtime.v2.engine import normalize_plan
from agent_runtime.v2.worker import tick
from agent_runtime.v2.api import create_app


def test_commit_replay_and_rollback(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings)
    def change(db,j,b):
        b['title']='committed'
        return {'ok':True}
    store.node_commit(job['id'],'node',change)
    result=Store(store.root).node_commit(job['id'],'node',lambda *a:pytest.fail('repeated side effect'))
    assert result=={'ok':True}
    def failure(db,j,b):
        store.revision(db,b,[dict(number=1,text='will roll back',complete=True)])
        raise RuntimeError()
    with pytest.raises(RuntimeError):store.node_commit(job['id'],'broken',failure)
    assert store.get('books',book['id'])['candidate'] is None


def test_restart_after_model_response_before_commit(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings)
    original=store.node_commit
    def crash(*args):raise RuntimeError('simulated exit')
    store.node_commit=crash
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        tick(store,Engine(store,gateway,saver))
    assert store.get('jobs',job['id'])['budget']['calls']==1
    recovered=Store(store.root)
    recovered.update_job(job['id'],status='queued')
    gateway=Gateway(recovered,settings,lambda *a:pytest.fail('charged again'))
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        tick(recovered,Engine(recovered,gateway,saver))
    assert recovered.get('jobs',job['id'])['status']=='waiting_author'
    assert recovered.get('jobs',job['id'])['budget']['calls']==1


def test_pause_cancel_and_replan_safeguards(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings)
    client=TestClient(create_app(store.root))
    store.update_job(job['id'],status='running')
    assert client.post(f"/api/v2/jobs/{job['id']}/pause",json={}).status_code==200
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        tick(store,Engine(store,gateway,saver))
    assert store.get('jobs',job['id'])['status']=='paused'
    assert store.get('jobs',job['id'])['budget']['calls']==0
    with store.tx() as db:
        b=store.get('books',book['id'],db)
        rev=store.revision(db,b,[dict(number=1,text='原稿一',complete=True),dict(number=2,text='原稿二',complete=True)])
        j=store.get('jobs',job['id'],db);j['revision']=rev['id'];store.put('jobs',job['id'],j,db)
    brief=dict(premise='原构思',chapter_count=1,target_chars=1000)
    r=client.post(f"/api/v2/jobs/{job['id']}/decisions",json=dict(action='replan',expected_version=b['version'],brief=brief))
    assert r.status_code==409
    assert store.get('revisions',rev['id'])['chapters'][1]['text']=='原稿二'


def test_export_external_edit_and_restore(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings,count=1)
    store.update_job(job['id'],status='cancelled')
    with store.tx() as db:
        b=store.get('books',book['id'],db)
        rev=store.revision(db,b,[dict(number=1,text='我打开了门。\n\n门外有人。',complete=True)],complete=True)
    store.adopt(book['id'],rev['id'],b['version'], author_override=True, override_reason='测试作者明确采纳完整候选')
    client=TestClient(create_app(store.root))
    version=store.get('books',book['id'])['version']
    path=f"/api/v2/books/{book['id']}/exports"
    r=client.post(path,json={'expected_version':version})
    assert r.status_code==200
    target=Path(r.json()['path']);assert '\n\n' not in target.read_text(encoding='utf-8').split('1\n')[-1]
    target.write_text('外部修改',encoding='utf-8')
    assert client.post(path,json={'expected_version':version}).status_code==409
    changed=store.edit(book['id'],version,1,'新段落。')
    assert store.get('books',book['id'])['accepted']==rev['id']
    restored=store.restore(book['id'],rev['id'],version+1)
    assert restored['chapters']==rev['chapters']
    assert restored['id']!=rev['id']


def test_different_book_revision_cannot_be_adopted(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings)
    store.update_job(job['id'],status='cancelled')
    other=store.create_book('other',book['brief'])
    with store.tx() as db:
        rev=store.revision(db,other,[dict(number=1,text='x',complete=True)],complete=True)
    with pytest.raises(Conflict):store.adopt(book['id'],rev['id'],0)


def test_transient_errors_and_json_repair_are_charged(setup,monkeypatch):
    waits=[]
    monkeypatch.setattr('agent_runtime.v2.gateway.time.sleep',lambda seconds: waits.append(seconds))
    store,settings=setup
    class RateLimit(Exception):status_code=429
    calls=[]
    def transport(*args):
        calls.append(1)
        if len(calls)==1:raise RateLimit()
        if len(calls)==2:return response('bad json')
        return response('{"facts":[]}')
    gateway,book,job=new_job(store,settings,transport)
    assert gateway.structured(job['id'],'json','extract',{'JSON_CONTRACT':{'facts':[]}})=={'facts':[]}
    assert store.get('jobs',job['id'])['budget']['calls']==3
    assert sum(waits)>=30


@pytest.mark.parametrize('marker',['\nCHAPTER_END',' CHAPTER_END','<CHAPTER_END>','\n<CHAPTER_END>'])
def test_bare_end_marker_does_not_continue(setup,marker):
    store,settings=setup
    def transport(*args):
        return response('我走到了门口。'+marker) if args[-1]=='write' else fake(*args)
    gateway,book,job=new_job(store,settings,transport,count=1)
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver);tick(store,engine)
        store.update_job(job['id'],stage='write',status='queued');tick(store,engine)
    assert store.get('jobs',job['id'])['stage']=='extract'
    assert store.get('jobs',job['id'])['budget']['calls']==2


def test_author_interrupt_persists_and_resumes(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings,count=1)
    config={'configurable':{'thread_id':job['id']}}
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        tick(store,engine);tick(store,engine)
        assert engine.graph.get_state(config).next==('approve',)
    store.update_job(job['id'],status='queued',stage='write')
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        tick(store,engine)
        assert not engine.graph.get_state(config).next
        tick(store,engine)
    assert store.get('jobs',job['id'])['stage']=='extract'


def test_exact_loop_removal_preserves_unique_content():
    block=['他反复把那张纸推到我面前，仍然说着同样的条件。','我没有签字，只把该问的话又清清楚楚地问了一遍。','门外的雨还没有停，柜台上的钟已经过了十点。']
    source='开场。\n'+'\n'.join(block*9)+'\n最终我离开了。'
    result=collapse_loops(source)
    assert result=='开场。\n'+'\n'.join(block)+'\n最终我离开了。'
    assert collapse_loops('不。\n不。\n不。')=='不。\n不。\n不。'


def test_exact_scene_duplicate_twice_is_collapsed():
    scene=[
        '周母把亲戚叫到客厅，指着我哭诉。',
        '二婶和三叔轮流逼我认错，所有人都等着我低头。',
        '我打开手机，告诉他们证据已经完整保存。',
        '客厅里只剩下录音播放的声音，周母的脸色变了。',
        '我收起手机，转身联系律师，决定把事情交给法律。',
    ]
    source='\n'.join(scene+scene)
    assert collapse_loops(source)=='\n'.join(scene)


def test_prefix_replay_keeps_only_new_tail():
    prefix='\n'.join([
        '我把整理好的证据放到桌上，逐项告诉他每一份文件对应的事实和时间。',
        '周明远的脸色瞬间变了，他盯着那些材料，半天没有说出一句完整的话。',
        '他伸手想抢走硬盘，我侧身避开，把证据重新收进包里。',
        '我告诉他这件事必须交给律师处理，任何私下争吵都不能改变已经发生的事实。',
        '他沉默下来，终于不再替母亲辩解，只低头看着地板上被踩皱的纸张。',
    ])
    response=prefix+'\n我转身离开卧室，拨通了律师的电话。'
    assert strip_prefix_replay(prefix,response)=='我转身离开卧室，拨通了律师的电话。'


def test_bridge_uses_last_anchor_and_respects_remaining_ceiling():
    prefix='\n'.join([
        '我把整理好的证据放到桌上，逐项告诉他每一份文件对应的事实和时间。',
        '周明远的脸色瞬间变了，他盯着那些材料，半天没有说出一句完整的话。',
        '我告诉他这件事必须交给律师处理，任何私下争吵都不能改变已经发生的事实。',
        '这场戏，终于到了落幕的时候。',
    ])
    response=prefix+'\n我拿出手机拨通律师的电话。\n他答应马上处理这份证据。\n我转身离开房间，准备迎接新的生活。'
    tail=tail_after_anchor(prefix,response)
    assert tail and tail.startswith('我拿出手机')
    bounded=bounded_paragraphs(tail,40)
    assert len(''.join(bounded.split()))<=40 and bounded.endswith('。')


def test_looping_generation_is_regenerated_instead_of_appended(setup):
    store,settings=setup
    calls=[]
    bad='\n'.join(['他把那只表放在柜台上，却又把同一个问题重复问了一遍。','我说过了，我们现在需要先看清这只表到底是谁的。']*10)
    assert generation_loop(bad)
    def transport(*args):
        if args[-1]!='write':return fake(*args)
        calls.append(args)
        return response(bad,'length') if len(calls)==1 else response('我把表收好，约他们明天来取。\n<CHAPTER_END>')
    gateway,book,job=new_job(store,settings,transport,count=1)
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver);tick(store,engine)
        store.update_job(job['id'],stage='write',status='queued');tick(store,engine)
    rev=store.projection(book['id'])['candidate']
    assert rev['chapters'][0]['text']=='我把表收好，约他们明天来取。'
    assert len(calls)==2
    assert calls[0][2]<8192


def test_replan_allocates_remaining_words_without_changing_written_goals():
    locked=[dict(number=i+1,goal='既有剧情',target_chars=1000) for i in range(4)]
    planned=normalize_plan({'chapters':[dict(goal='新计划',target_chars=1000) for _ in range(8)]},
        {'chapter_count':8,'target_chars':12000},locked)
    assert planned['chapters'][:4]==locked
    assert sum(c['target_chars'] for c in planned['chapters'])==12000
    assert all(c['target_chars']==2000 for c in planned['chapters'][4:])


@pytest.mark.parametrize('interrupted',[False,True])
def test_stream_persists_visible_text_and_usage(setup,monkeypatch,interrupted):
    from types import SimpleNamespace as NS
    import openai
    store,settings=setup
    _,book,job=new_job(store,settings)
    monkeypatch.setenv('OPENAI_COMPATIBLE_API_KEY','test-only-not-a-real-key')
    class Stream:
        def __iter__(self):
            yield NS(id='test',model='test',usage=None,choices=[NS(delta=NS(content='我收好表。'),finish_reason=None)])
            if interrupted:raise TimeoutError('connection lost')
            yield NS(id='test',model='test',usage=None,choices=[NS(delta=NS(content='<CHAPTER_END>'),finish_reason='stop')])
            yield NS(id='test',model='test',usage=NS(model_dump=lambda:dict(total_tokens=7,prompt_tokens=3,completion_tokens=4)),choices=[])
        def close(self):pass
    class Client:
        def __init__(self,**kwargs):
            assert kwargs['max_retries']==0
            self.chat=NS(completions=NS(create=self.create))
        def create(self,**kwargs):
            assert kwargs['stream'] is True
            assert kwargs['extra_body']['enable_thinking'] is False
            assert kwargs['temperature'] == 0.7
            assert kwargs['top_p'] == 0.8
            assert kwargs['presence_penalty'] == 1.5
            return Stream()
        def __enter__(self):return self
        def __exit__(self,*args):pass
    monkeypatch.setattr(openai,'OpenAI',Client)
    gateway=Gateway(store,settings)
    if interrupted:
        with pytest.raises(Conflict):gateway.call(job['id'],'stream','write',{'当前章节':{'number':1}})
        assert store.all('calls')[0]['status']=='unknown'
        assert store.get('jobs',job['id'])['partial']['text']=='我收好表。'
    else:
        result=gateway.call(job['id'],'stream','write',{'当前章节':{'number':1}})
        assert result['text']=='我收好表。<CHAPTER_END>'
        assert store.get('jobs',job['id'])['budget']['tokens']==7
    assert store.get('jobs',job['id'])['budget']['calls']==1


def existing_book(store,settings,count=3):
    gateway,book,job=new_job(store,settings,count=count)
    store.update_job(job['id'],status='cancelled')
    with store.tx() as db:
        b=store.get('books',book['id'],db)
        b['title']='原题'
        b['plan']=dict(title='原题',lead='原导语',chapters=[dict(number=i+1,goal='既有事件',target_chars=100) for i in range(count)])
        rev=store.revision(db,b,[dict(number=i+1,text=f'我保存了第{i+1}章的全部内容。',complete=True) for i in range(count)],complete=True)
    store.adopt(book['id'],rev['id'],b['version'], author_override=True, override_reason='测试作者明确采纳完整候选')
    return gateway,store.get('books',book['id']),rev


def test_merge_preserves_text_and_formal_version(setup):
    store,settings=setup
    gateway,book,original=existing_book(store,settings)
    merged=store.merge(book['id'],book['version'],[[1,2],[3]])
    assert merged['chapters'][0]['text']==original['chapters'][0]['text']+'\n\n'+original['chapters'][1]['text']
    current=store.get('books',book['id'])
    assert current['accepted']==original['id']
    assert current['brief']['chapter_count']==2
    assert current['memory_dirty'] is True
    with pytest.raises(Conflict):store.merge(book['id'],current['version'],[[1],[1]])


def test_metadata_export_is_pinned_to_accepted_version(setup):
    store,settings=setup
    gateway,book,original=existing_book(store,settings,count=1)
    store.metadata(book['id'],book['version'],'新题','新导语')
    current=store.get('books',book['id'])
    client=TestClient(create_app(store.root))
    r=client.post(f"/api/v2/books/{book['id']}/exports",json={'expected_version':current['version']})
    assert r.status_code==200
    assert r.json()['text'].startswith('原题\n原导语')
    assert store.get('revisions',current['candidate'])['title']=='新题'


def test_scoped_author_request_does_not_need_reviewer_permission(setup):
    store,settings=setup
    gateway,book,original=existing_book(store,settings,count=1)
    job=store.create_job(book['id'],book['version'],'revise','把结尾写得平静些',
        dict(base_calls=20,hard_calls=30,base_tokens=1000000,hard_tokens=2000000,hard_cost=None),
        'author-edit-test',snapshot(store.root,gateway.defaults()),chapter_scope=[1])
    assert job['stage']=='repair'
    assert job['issues'][0]['origin']=='author'
    # Editing a paused job keeps used budget and points subsequent work at the edit.
    store.update_job(job['id'],status='paused')
    changed=store.edit(book['id'],store.get('books',book['id'])['version'],1,'我关上了门，屋里安静下来。')
    current=store.get('jobs',job['id'])
    assert current['revision']==changed['id']
    assert current['status']=='paused'
    assert current['budget']['calls']==0


def test_malformed_fact_quote_never_crashes_valid_chapter(setup):
    store,settings=setup
    def transport(*args):
        if args[-1]=='extract':return response('{"facts":[{"kind":"event","content":"推断","quote":40}]}')
        return fake(*args)
    gateway,book,job=new_job(store,settings,transport,count=1)
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver);tick(store,engine)
        store.update_job(job['id'],stage='write',status='queued')
        for _ in range(15):
            if not tick(store,engine):break
    current=store.get('jobs',job['id'])
    assert current['status']=='candidate_ready'
    assert current['warnings']
    assert store.projection(book['id'])['candidate']['facts'][0]['kind']=='source_excerpt'


def test_json_repair_does_not_echo_unbounded_whitespace(setup):
    store,settings=setup
    seen=[]
    def transport(*args):
        seen.append(args)
        if len(seen)==1:return response('{"facts":['+'\n'*200000,'length')
        assert len(args[1][-1]['content'])<10000
        return response('{"facts":[]}')
    gateway,book,job=new_job(store,settings,transport)
    assert gateway.structured(job['id'],'whitespace','extract',{'JSON_CONTRACT':{'facts':[]}})=={'facts':[]}
    assert len(seen)==2


def test_unique_quote_recovers_incorrect_paragraph_number(setup):
    store,settings=setup
    def transport(*args):
        if args[-1]=='review':
            return response(json.dumps({'issues':[dict(chapter=1,paragraph=999,quote='我推开门，终于说出了那个决定。',category='因果',reason='请检查事件承接',suggestion='保留核心事件',certainty='clear',protected=False)]}))
        return fake(*args)
    gateway,book,job=new_job(store,settings,transport,count=1)
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver);tick(store,engine)
        store.update_job(job['id'],stage='write',status='queued')
        for _ in range(30):
            if not tick(store,engine):break
    issue=store.get('books',book['id'])['issues'][0]
    assert issue['status']=='pending'  # A located quote alone does not confirm a causal contradiction.
    assert issue['paragraph']==1 and issue['reported_paragraph']==999
