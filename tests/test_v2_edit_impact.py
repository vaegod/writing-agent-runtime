"""Author-edit dependency scopes with real stages and offline transports."""
from copy import deepcopy
import json

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, new_job, response
from agent_runtime.v2.api import create_app
from agent_runtime.v2.batch_edit import BatchEdits
from agent_runtime.v2.edit_impact import make_plan, prepare_facts, formatting_only, plan_valid
from agent_runtime.v2.efficiency import remember_chapter_checks, cached_chapter_checks
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.primitives import digest
from agent_runtime.v2.quality import coverage_report, lines
from agent_runtime.v2.story import valid_fact, memory


def fixture_data():
    texts=['我在门口拿到了铜钥匙。\n我把信放进口袋。',
           '我带着铜钥匙走到门边。\n我拍掉了外套上的雨。',
           '我把铜钥匙插进门锁，打开了门。', '我在窗前听雨。', '我把日记收好了。']
    chapters=[dict(number=n,text=t,complete=True) for n,t in enumerate(texts,1)]
    facts=[]
    for n,c in enumerate(chapters,1):
        deps=[n-1] if n in {2,3} else []
        facts.append(dict(id='f'+str(n),chapter=n,paragraph=1,quote=lines(c['text'])[0],
            content='原有事实'+str(n),kind='event',event_mode='occurrence',status='pending',
            source_hash=digest(c['text']),dependencies=[dict(chapter=d,hash=digest(chapters[d-1]['text'])) for d in deps]))
    return dict(id='old',chapters=chapters,facts=facts,impacts=[],title='测试',lead='',complete=True)


def checks_for(chapters):
    return [dict(chapter=c['number'],pov='pass',quote=lines(c['text'])[0],quote_paragraph=1,
        segments=[dict(start=1,end=len(lines(c['text'])),source='direct',quote_paragraph=1,source_paragraph=1)]) for c in chapters]


def seed(setup,transport=None,cache=False):
    store,settings=setup
    def forbidden(*args):raise AssertionError('Unexpected model request')
    gateway,book,job=new_job(store,settings,transport or forbidden,count=5)
    data=fixture_data()
    with store.tx() as db:
        book=store.get('books',book['id'],db)
        book['plan']=dict(chapters=[dict(number=n,goal='当前亲历场景',target_chars=100) for n in range(1,6)])
        rev=store.revision(db,book,data['chapters'],data['facts'],'fixture',True)
    store.update_job(job['id'],status='paused',stage='review',revision=rev['id'],refresh_queue=[])
    book=store.get('books',book['id']);job=store.get('jobs',job['id'])
    if cache:
        payload=dict(chapter_checks=checks_for(rev['chapters']))
        cov=coverage_report(rev,payload,[],True)
        reuse=remember_chapter_checks(job,book,rev,payload,cov,[])
        store.update_job(job['id'],review_reuse=reuse)
    return store,gateway,book,store.get('jobs',job['id']),rev


@pytest.mark.parametrize('kind',['blank_lines','indent','inner_space','word_join','paragraph_join','punctuation','negation'])
def test_only_proven_line_edge_and_blank_line_edits_are_formatting(kind):
    old=fixture_data();new=deepcopy(old['chapters'])
    edits=dict(blank_lines=old['chapters'][0]['text'].replace('\n','\n\n'),
        indent='  '+old['chapters'][0]['text'].replace('\n','\n  '),
        inner_space=old['chapters'][0]['text'].replace('铜钥匙','铜 钥匙'),
        word_join='我说 now here。',paragraph_join=old['chapters'][0]['text'].replace('\n',''),
        punctuation=old['chapters'][0]['text'].replace('。','？'),negation=old['chapters'][0]['text'].replace('拿到了','没拿到'))
    new[0]['text']=edits[kind]
    assert formatting_only(old['chapters'],new) is (kind in {'blank_lines','indent'})


def test_dependency_closure_and_unknown_context_are_separate_without_model_certification():
    old=fixture_data();new=deepcopy(old['chapters']);new[0]['text']=new[0]['text'].replace('铜','银')
    saved=deepcopy(old);plan=make_plan(dict(brief={},plan={}),old,new)
    assert plan['model_refresh_chapters']==[1,2,3]
    assert plan['dependent_chapters']==[2,3] and plan['local_index_chapters']==[4,5]
    assert plan['review_chapters']==[1,2,3,4,5] and plan['final_full_review_required']
    facts=prepare_facts(old,new,plan)
    assert old==saved and not any(f['chapter']==1 for f in facts)
    assert all(f['context_stale'] for f in facts)
    assert not any(valid_fact(f,new) for f in facts)
    assert not memory(dict(chapters=new,facts=facts),{})['event']


@pytest.mark.parametrize('damage',['no_facts','stale_hash','invented_quote','bad_dependency'])
def test_absent_or_invalid_dependency_evidence_does_not_imply_independence(damage):
    old=fixture_data()
    if damage=='no_facts':old['facts']=[]
    elif damage=='stale_hash':old['facts'][1]['source_hash']='wrong'
    elif damage=='invented_quote':old['facts'][1]['quote']='原文没有的依赖证明'
    else:old['facts'][1]['dependencies'][0]['hash']='wrong'
    new=deepcopy(old['chapters']);new[0]['text']=new[0]['text'].replace('铜','银')
    plan=make_plan(dict(brief={},plan={}),old,new)
    assert plan['model_refresh_chapters']==[1] and plan['local_index_chapters']==[2,3,4,5]
    assert plan['review_chapters']==[1,2,3,4,5]


def test_formatting_reanchors_facts_and_dependency_hashes_without_renewing_author_trust(setup):
    store,_,book,job,old=seed(setup)
    with store.tx() as db:
        raw=store.get('revisions',old['id'],db)
        # Seed an existing author decision in its own immutable source snapshot.
        facts=deepcopy(raw['facts']);facts[1].update(status='author_confirmed',quote='铜钥匙')
        current=store.get('books',book['id'],db)
        old=store.revision(db,current,raw['chapters'],facts,'fixture-author-decision',True)
    store.update_job(job['id'],revision=old['id'])
    book=store.get('books',book['id'])
    new=store.edit(book['id'],book['version'],2,old['chapters'][1]['text'].replace('\n','\n\n'))
    assert new['impacts']==old['impacts']==[]
    assert all(valid_fact(f,new['chapters']) for f in new['facts'])
    f2=next(f for f in new['facts'] if f['chapter']==2)
    assert f2['status']=='author_confirmed' and f2['paragraph']==1
    f3=next(f for f in new['facts'] if f['chapter']==3)
    assert f3['dependencies'][0]['hash']==digest(new['chapters'][1]['text'])
    current_job=store.get('jobs',job['id'])
    assert current_job['stage']=='review' and current_job['refresh_queue']==[] and current_job['status']=='paused'
    assert not store.get('books',book['id'])['memory_dirty']
    assert not store.all('calls')


def test_formatting_reuses_valid_source_checks_but_still_runs_one_full_main_review(setup):
    calls=[]
    def transport(profile,messages,output,json_mode,task):
        calls.append(task);payload=json.loads(messages[-1]['content'])
        assert task=='review'
        assert [c['chapter'] for c in payload['正文']]==[1,2,3,4,5]
        return response('{"issues":[]}')
    store,gateway,book,job,old=seed(setup,transport,cache=True)
    new=store.edit(book['id'],book['version'],2,old['chapters'][1]['text'].replace('\n','\n\n'))
    current_job=store.get('jobs',job['id']);current_book=store.get('books',book['id'])
    assert current_job['author_edit_plan']['rebound_check_chapters']==[2,3,4,5]
    assert [r['chapter'] for r in cached_chapter_checks(current_job,current_book,new)]==[1,2,3,4,5]
    store.update_job(job['id'],status='running')  # Simulate an explicit author resume in the isolated fixture.
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).review(dict(job_id=job['id']))
    final=store.get('jobs',job['id'])
    assert calls==['review'] and final['budget']['calls']==1
    assert all(r['pov']=='pass' for r in final['quality_report']['coverage'])
    assert final['quality_report']['author_edit_scope']['rebound_check_chapters']==[2,3,4,5]


def test_semantic_edit_extracts_known_closure_only_and_keeps_unknowns_for_full_review(setup):
    calls=[]
    def transport(profile,messages,output,json_mode,task):
        payload=json.loads(messages[-1]['content'])
        if task=='extract':
            c=payload['章节'];calls.append((task,c['number']))
            return response(json.dumps(dict(facts=[dict(kind='event',content='当前章原文',quote=lines(c['text'])[0],paragraph=1,
                event_mode='occurrence',temporal_scope='current',depends_on=[])])))
        assert task=='review';calls.append((task,'all'))
        assert [c['chapter'] for c in payload['正文']]==[1,2,3,4,5]
        cs=[dict(number=c['chapter'],text='\n'.join(p['text'] for p in c['paragraphs'])) for c in payload['正文']]
        return response(json.dumps(dict(issues=[],chapter_checks=checks_for(cs),dependency_checks=[
            dict(chapter=c['number'],status='pass',quote=lines(c['text'])[0],reason='假响应验证流程') for c in cs[1:]])))
    store,gateway,book,job,old=seed(setup,transport)
    new=store.edit(book['id'],book['version'],1,old['chapters'][0]['text'].replace('铜','银'))
    scoped=store.get('jobs',job['id'])
    assert scoped['author_edit_plan']['model_refresh_chapters']==[1,2,3]
    assert scoped['author_edit_plan']['local_index_chapters']==[4,5]
    store.update_job(job['id'],status='running')
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        for _ in range(5):engine.extract(dict(job_id=job['id']))
        refreshed=store.get('jobs',job['id'])
        assert refreshed['stage']=='review' and refreshed['refresh_queue']==[]
        assert store.get('books',book['id'])['memory_dirty_chapters']==[4,5]
        engine.review(dict(job_id=job['id']))
    final=store.get('jobs',job['id'])
    assert calls==[('extract',1),('extract',2),('extract',3),('review','all')]
    assert final['author_edit_refresh_stats']==dict(model_chapters=[1,2,3],local_chapters=[4,5])
    assert store.get('revisions',final['revision'])['chapters']==new['chapters']
    assert store.get('books',book['id'])['accepted'] is None


@pytest.mark.parametrize('change',['brief','plan','prose','policy'])
def test_changed_basis_never_uses_free_local_refresh_or_rebound_pass_silently(setup,change,monkeypatch):
    calls=[]
    def transport(profile,messages,output,json_mode,task):
        calls.append(task);assert task=='extract'
        return response('{"facts":[]}')
    store,gateway,book,job,old=seed(setup,transport)
    store.edit(book['id'],book['version'],1,old['chapters'][0]['text'].replace('铜','银'))
    store.update_job(job['id'],extract_chapter=4,refresh_queue=[4,5])
    if change in {'brief','plan'}:
        with store.tx() as db:
            b=store.get('books',book['id'],db);b[change]['new']='新的作者要求';store.put('books',b['id'],b,db)
    elif change=='prose':
        with store.tx() as db:
            b=store.get('books',book['id'],db);prior=store.get('revisions',b['candidate'],db)
            cs=deepcopy(prior['chapters']);cs[3]['text']+='\n我改变了决定。'
            new=store.revision(db,b,cs,prior['facts'],'fixture',True)
        store.update_job(job['id'],revision=new['id'])
    else:monkeypatch.setattr('agent_runtime.v2.edit_impact.POLICY_HASH','new-policy')
    store.update_job(job['id'],status='running')
    with SqliteSaver.from_conn_string(':memory:') as saver:Engine(store,gateway,saver).extract(dict(job_id=job['id']))
    assert calls==['extract']
    final=store.get('jobs',job['id'])
    assert final['author_edit_refresh_stats']['model_chapters']==[4]
    assert any('范围已过期' in w for w in final['warnings'])
    assert 4 in store.get('books',book['id'])['memory_dirty_chapters']


def test_pending_scopes_survive_later_edits_without_rebilling_unknown_chapters(setup):
    store,_,book,job,old=seed(setup)
    store.edit(book['id'],book['version'],1,old['chapters'][0]['text'].replace('铜','银'))
    b=store.get('books',book['id']);rev=store.get('revisions',b['candidate'])
    store.edit(b['id'],b['version'],5,rev['chapters'][4]['text'].replace('日记','笔记'))
    result=store.get('jobs',job['id'])['author_edit_plan']
    assert result['model_refresh_chapters']==[1,2,3,5] and result['local_index_chapters']==[4]
    assert store.get('jobs',job['id'])['refresh_queue']==[1,2,3,4,5]


def test_legacy_pending_work_is_not_silently_shrunk_by_a_new_format_edit(setup):
    store,_,book,job,old=seed(setup)
    store.update_job(job['id'],stage='extract',extract_chapter=1,refresh_queue=[1,2,3,4,5])
    store.edit(book['id'],book['version'],2,old['chapters'][1]['text'].replace('\n','\n\n'))
    current=store.get('jobs',job['id'])
    assert current['refresh_queue']==[1,2,3,4,5]
    assert current['author_edit_plan']['model_refresh_chapters']==[1,2,3,4,5]


@pytest.mark.parametrize('dirty',[None,[]])
def test_legacy_global_dirty_flag_without_a_scope_keeps_all_pending_work(setup,dirty):
    store,_,book,job,old=seed(setup)
    with store.tx() as db:
        b=store.get('books',book['id'],db);b.update(memory_dirty=True,memory_dirty_chapters=dirty)
        store.put('books',b['id'],b,db)
    b=store.get('books',book['id'])
    store.edit(b['id'],b['version'],2,old['chapters'][1]['text'].replace('\n','\n\n'))
    current=store.get('jobs',job['id'])
    assert current['refresh_queue']==[1,2,3,4,5]
    assert current['author_edit_plan']['review_chapters']==[1,2,3,4,5]
    assert store.get('books',b['id'])['memory_dirty']


def test_batch_preview_and_atomic_save_expose_the_same_scope_without_preview_writes(setup):
    store,_,book,job,old=seed(setup)
    edits=[dict(number=1,text=old['chapters'][0]['text'].replace('铜','银'))]
    service=BatchEdits(store);revision_count=len(store.all('revisions'))
    preview=service.preview(book['id'],book['version'],old['id'],edits)
    assert len(store.all('revisions'))==revision_count
    assert preview['impact']['model_refresh_chapters']==[1,2,3]
    saved=service.save(book['id'],book['version'],old['id'],edits,preview['preview_token'])
    assert saved['impact']==preview['impact'] and len(store.all('revisions'))==revision_count+1
    assert store.get('jobs',job['id'])['status']=='paused' and not store.all('calls')


def test_single_chapter_noop_does_not_reset_progress_or_create_versions(setup):
    store,_,book,job,old=seed(setup);before=store.get('jobs',job['id'])
    returned=store.edit(book['id'],book['version'],2,old['chapters'][1]['text'])
    assert returned['id']==old['id'] and store.get('jobs',job['id'])==before
    assert store.get('books',book['id'])['version']==book['version']


@pytest.mark.parametrize('change',['instruction','profile','skill_source','brief','plan'])
def test_formatting_never_rebinds_checks_after_contract_or_profile_changes(setup,change):
    store,_,book,job,old=seed(setup,cache=True)
    if change in {'brief','plan'}:
        with store.tx() as db:
            b=store.get('books',book['id'],db);b[change]['new']='新要求';store.put('books',b['id'],b,db)
    else:
        updated=store.get('jobs',job['id'])
        if change=='instruction':updated['instruction']='作者新增要求'
        elif change=='profile':updated['snapshot']['profiles']['editor']['model']='another-model'
        else:updated['snapshot']['files']['new-rule']=dict(hash='changed-source')
        store.update_job(job['id'],instruction=updated['instruction'],snapshot=updated['snapshot'])
    b=store.get('books',book['id'])
    new=store.edit(b['id'],b['version'],2,old['chapters'][1]['text'].replace('\n','\n\n'))
    current=store.get('jobs',job['id'])
    assert current['author_edit_plan']['rebound_check_chapters']==[]
    assert cached_chapter_checks(current,store.get('books',book['id']),new)==[]
    assert current['status']=='paused' and not store.all('calls')


@pytest.mark.parametrize('damage',['uncertain','missing_segments','bad_source'])
def test_invalid_cached_source_proof_is_not_rebound(setup,damage):
    store,_,book,job,old=seed(setup,cache=True)
    current=store.get('jobs',job['id']);row=current['review_reuse']['pov']['2']['check']
    if damage=='uncertain':row['pov']='uncertain'
    elif damage=='missing_segments':row['segments']=[]
    else:row['segments'][0]['source_paragraph']=999
    store.update_job(job['id'],review_reuse=current['review_reuse'])
    new=store.edit(book['id'],book['version'],2,old['chapters'][1]['text'].replace('\n','\n\n'))
    current=store.get('jobs',job['id'])
    assert 2 not in current['author_edit_plan']['rebound_check_chapters']
    assert 2 not in [r['chapter'] for r in cached_chapter_checks(current,store.get('books',book['id']),new)]


def test_formatting_inside_unknown_semantic_context_is_still_reviewed():
    old=fixture_data();cs=deepcopy(old['chapters'])
    cs[0]['text']=cs[0]['text'].replace('铜','银');cs[3]['text']='  '+cs[3]['text']
    plan=make_plan(dict(brief={},plan={}),old,cs)
    assert plan['formatting_chapters']==[4] and 4 in plan['local_index_chapters']
    assert 4 in plan['review_chapters']
    assert next(f for f in prepare_facts(old,cs,plan) if f['chapter']==4)['context_stale']


def test_unknown_local_index_does_not_inherit_old_author_confirmation(setup):
    store,gateway,book,job,old=seed(setup)
    with store.tx() as db:
        b=store.get('books',book['id'],db);facts=deepcopy(old['facts']);facts[3]['status']='author_confirmed'
        source=store.revision(db,b,old['chapters'],facts,'fixture-author-decision',True)
    store.update_job(job['id'],revision=source['id'])
    b=store.get('books',book['id'])
    store.edit(b['id'],b['version'],1,source['chapters'][0]['text'].replace('铜','银'))
    store.update_job(job['id'],status='running',extract_chapter=4,refresh_queue=[4])
    with SqliteSaver.from_conn_string(':memory:') as saver:Engine(store,gateway,saver).extract(dict(job_id=job['id']))
    final=store.get('jobs',job['id']);rev=store.get('revisions',final['revision'])
    assert not store.all('calls') and all(f['status']=='pending' and f['kind']=='source_excerpt' for f in rev['facts'] if f['chapter']==4)
    assert store.get('revisions',source['id'])['facts'][3]['status']=='author_confirmed'
    assert 4 in store.get('books',book['id'])['memory_dirty_chapters']


def test_degraded_required_extraction_keeps_memory_pending(setup):
    def transport(*args):return response('{"facts":[]}')
    store,gateway,book,job,old=seed(setup,transport)
    store.edit(book['id'],book['version'],1,old['chapters'][0]['text'].replace('铜','银'))
    store.update_job(job['id'],status='running')
    with SqliteSaver.from_conn_string(':memory:') as saver:Engine(store,gateway,saver).extract(dict(job_id=job['id']))
    assert 1 in store.get('books',book['id'])['memory_dirty_chapters']
    assert store.get('jobs',job['id'])['budget']['calls']==1
