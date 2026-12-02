"""No-provider workbench checking and atomic author edit contracts."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json

import pytest
from fastapi.testclient import TestClient

from test_v2_runtime import setup, new_job
from agent_runtime.v2.api import create_app
from agent_runtime.v2.gateway import Gateway
from agent_runtime.v2.offline_check import check_manuscript
from agent_runtime.v2.quality_regression import load_cases
from agent_runtime.v2.primitives import digest


@pytest.fixture
def author_book(setup,monkeypatch):
    store,settings=setup
    def forbidden(*args,**kwargs): raise AssertionError('Free checking and author edits must not call models')
    monkeypatch.setattr(Gateway,'call',forbidden)
    monkeypatch.setattr(Gateway,'structured',forbidden)
    _,book,job=new_job(store,settings,count=3)
    with store.tx() as db:
        book=store.get('books',book['id'],db)
        book['plan']=dict(chapters=[dict(number=n,goal='当前亲历场景') for n in (1,2,3)])
        chapters=[dict(number=n,text=f'我核对第{n}份文件。\n我收好了账本。',complete=True) for n in (1,2,3)]
        facts=[dict(chapter=n,quote=f'我核对第{n}份文件。',content=f'第{n}章事实') for n in (1,2,3)]
        rev=store.revision(db,book,chapters,facts,'fixture',True)
    store.update_job(job['id'],status='paused',stage='extract',revision=rev['id'],extract_chapter=1,
                     refresh_queue=[1,2,3],after_extract='review',refresh_after='review')
    return store,TestClient(create_app(store.root)),store.get('books',book['id']),store.get('jobs',job['id']),rev


def state(store):
    with store.read() as db:
        return {t:db.execute('SELECT * FROM '+t+' ORDER BY rowid').fetchall() for t in
            ('books','jobs','revisions','calls','operations','events','chapter_versions','content_versions','memory_versions','settings','job_index')}


def request(book,rev):
    return dict(expected_version=book['version'],source_revision=rev['id'],edits=[
        dict(number=1,text=rev['chapters'][0]['text'].replace('收好了','锁好了')),
        dict(number=3,text=rev['chapters'][2]['text'].replace('收好了','装好了'))])


def endpoints(book):
    return '/api/v2/books/'+book['id']


def test_free_report_is_current_deterministic_and_entirely_readonly(author_book):
    store,client,book,job,rev=author_book
    before=state(store)
    a=client.get(endpoints(book)+'/offline-check')
    assert a.status_code==200
    report=a.json()
    assert report==client.get(endpoints(book)+'/offline-check').json()
    assert report['revision']==rev['id'] and report['book_version']==book['version']
    assert report['read_only'] and report['model_calls']==0 and report['checked_chapters']==[1,2,3]
    assert state(store)==before


def manuscript(texts,notes='',goals=None):
    book=dict(id='book',version=1,brief=dict(author_notes=notes),plan=dict(chapters=goals or []))
    rev=dict(id='current',chapters=[dict(number=n,text=t) for n,t in enumerate(texts,1)])
    return book,rev


@pytest.mark.parametrize('text',[
    '我推开咖啡馆的门，风铃清脆地响了一声。\n我推开咖啡馆的门，风铃清脆地响了一声。',
    '我已经上车。\n汽车驶离剧场。\n我又走向车门。',
])
def test_explicit_mechanical_issues_have_valid_original_evidence(text):
    book,rev=manuscript([text]);saved=deepcopy((book,rev))
    report=check_manuscript(book,rev)
    assert report['counts']['confirmed']==1 and (book,rev)==saved
    for finding in report['findings']:
        for e in finding['evidence']:
            assert e['quote'] in rev['chapters'][e['chapter']-1]['text']


@pytest.mark.parametrize('case',load_cases(),ids=lambda c:c['id'])
def test_incident_controls_do_not_become_confirmed_literary_errors(case):
    book=dict(id='book',version=1,brief=dict(author_notes=case['input'].get('author_notes','')),plan={})
    rev=dict(id='current',chapters=deepcopy(case['input']['chapters']))
    before=deepcopy(rev)
    report=check_manuscript(book,rev)
    if case['judge_only']['disposition'] in {'normal','author_review'}:
        assert report['counts']['confirmed']==0,case['id']
    assert rev==before and report['model_calls']==0


def test_short_summary_blocks_are_review_leads_not_automatic_delete_permission():
    block='我不再是谁的附属品。\n我开始自己的新生活。'
    book,rev=manuscript([block,'我合上书。\n'+block])
    r=check_manuscript(book,rev)
    assert r['counts']['confirmed']==0
    assert len([f for f in r['findings'] if f['kind']=='repeated_block' and f['disposition']=='review'])==1


def test_retained_refrain_is_scoped_and_does_not_hide_unrelated_action_copy():
    refrain='我仍然等着春天。\n我仍然记得花开的声音。'
    action='我把一封盖着邮戳的信放进了抽屉。'
    book,rev=manuscript([refrain+'\n'+refrain+'\n'+action+'\n'+action])
    book['retained_issues']=[dict(quote=refrain)]
    report=check_manuscript(book,rev)
    assert report['counts']['confirmed']==1 and report['counts']['protected']>=1


@pytest.mark.parametrize('normal',[False,True])
def test_outline_timing_mismatch_is_only_a_hint_and_explicit_transition_clears_it(normal):
    text=('数周后，' if normal else '')+'我站在颁奖台上。\n刚才他还在大厦前求我帮忙。'
    book,rev=manuscript([text],goals=[dict(number=1,goal='数周后的颁奖典礼')])
    report=check_manuscript(book,rev)
    assert bool([f for f in report['findings'] if f['kind']=='timeline_hint']) is not normal
    assert not report['counts']['confirmed']


def test_building_wording_is_a_source_bound_hint_not_a_fact_verdict():
    book,rev=manuscript(['我站在启明大厦的废墟前。\n身后的启明大厦，在风雨中摇摇欲坠。'])
    report=check_manuscript(book,rev)
    assert report['counts']['review']==1 and report['counts']['confirmed']==0
    assert report['findings'][0]['kind']=='scene_state_hint'


def test_preview_preserves_every_record_and_checks_draft_not_saved_revision(author_book):
    store,client,book,job,rev=author_book;before=state(store)
    payload=request(book,rev)
    r=client.post(endpoints(book)+'/chapter-edits/preview',json=payload)
    assert r.status_code==200,r.text
    preview=r.json()
    assert preview['changed_chapters']==[1,3] and preview['untouched_chapters']==[2]
    assert preview['after_check']['draft'] and preview['after_check']['revision'] is None
    assert preview['after_check']['source_revision']==rev['id']
    assert len(preview['preview_token'])==64 and '锁好了' in preview['changes'][0]['diff']
    assert state(store)==before


def test_batch_save_creates_one_candidate_preserves_scope_pause_budget_and_replays(author_book):
    store,client,book,job,rev=author_book;before=state(store);payload=request(book,rev)
    preview=client.post(endpoints(book)+'/chapter-edits/preview',json=payload).json()
    payload['preview_token']=preview['preview_token']
    saved=client.post(endpoints(book)+'/chapter-edits/batch',json=payload)
    assert saved.status_code==200,saved.text
    result=saved.json();new=store.get('revisions',result['revision'])
    assert result['book_version']==book['version']+1 and result['changed_chapters']==[1,3]
    assert len(store.all('revisions'))==len(before['revisions'])+1
    assert new['chapters'][1]==rev['chapters'][1]
    assert len(new['facts'])==1 and new['facts'][0]['context_stale']
    assert {k:v for k,v in new['facts'][0].items() if not k.startswith('context_stale')}==rev['facts'][1]
    assert new['chapters'][0]['text']==payload['edits'][0]['text']
    assert store.get('jobs',job['id'])['status']=='paused'
    assert store.get('jobs',job['id'])['budget']==job['budget']
    assert store.get('books',book['id'])['accepted']==book['accepted']
    assert store.get('revisions',rev['id'])['chapters']==rev['chapters']
    assert result['check']['revision']==new['id'] and not result['check'].get('draft')
    after=state(store)
    duplicate=client.post(endpoints(book)+'/chapter-edits/batch',json=payload)
    assert duplicate.status_code==200 and duplicate.json()['replayed']
    assert state(store)==after and not store.all('calls')


@pytest.mark.parametrize('bad',['duplicate','missing_chapter','blank','extra_scope','string_chapter'])
def test_invalid_preview_never_changes_any_chapter(author_book,bad):
    store,client,book,job,rev=author_book;payload=request(book,rev)
    if bad=='duplicate':payload['edits'].append(payload['edits'][0])
    elif bad=='missing_chapter':payload['edits'][1]['number']=4
    elif bad=='blank':payload['edits'][1]['text']=' \n '
    elif bad=='extra_scope':payload['title']='偷偷修改标题'
    else:payload['edits'][0]['number']='1'
    before=state(store)
    r=client.post(endpoints(book)+'/chapter-edits/preview',json=payload)
    assert r.status_code==422,r.text
    assert state(store)==before


@pytest.mark.parametrize('tamper',['text','token','version','source'])
def test_preview_binding_rejects_unpreviewed_save_atomically(author_book,tamper):
    store,client,book,job,rev=author_book;payload=request(book,rev)
    p=client.post(endpoints(book)+'/chapter-edits/preview',json=payload).json()
    payload['preview_token']=p['preview_token']
    if tamper=='text':payload['edits'][0]['text']+='\n未预览的变化。'
    elif tamper=='token':payload['preview_token']='0'*64
    elif tamper=='version':payload['expected_version']+=1
    else:payload['source_revision']='other-version'
    before=state(store)
    r=client.post(endpoints(book)+'/chapter-edits/batch',json=payload)
    assert r.status_code==409,r.text
    assert state(store)==before


def test_new_candidate_after_preview_is_never_overwritten(author_book):
    store,client,book,job,rev=author_book;payload=request(book,rev)
    p=client.post(endpoints(book)+'/chapter-edits/preview',json=payload).json()
    store.edit(book['id'],book['version'],2,'我保留另一个窗口刚写的文字。')
    before=state(store)
    r=client.post(endpoints(book)+'/chapter-edits/batch',json=dict(payload,preview_token=p['preview_token']))
    assert r.status_code==409 and state(store)==before


@pytest.mark.parametrize('status',['queued','running','cleanup_pending','cleanup_error'])
def test_busy_task_blocks_preview_and_save_without_any_calls(author_book,status):
    store,client,book,job,rev=author_book;payload=request(book,rev)
    p=client.post(endpoints(book)+'/chapter-edits/preview',json=payload).json()
    store.update_job(job['id'],status=status)
    before=state(store)
    assert client.post(endpoints(book)+'/chapter-edits/preview',json=payload).status_code==409
    assert client.post(endpoints(book)+'/chapter-edits/batch',json=dict(payload,preview_token=p['preview_token'])).status_code==409
    assert client.get(endpoints(book)+'/offline-check').status_code==200
    assert state(store)==before


def test_noop_does_not_create_a_revision_and_earlier_refresh_scope_is_preserved(author_book):
    store,client,book,job,rev=author_book
    payload=dict(expected_version=book['version'],source_revision=rev['id'],edits=[dict(number=3,text=rev['chapters'][2]['text'])])
    p=client.post(endpoints(book)+'/chapter-edits/preview',json=payload).json();before=state(store)
    assert p['changed_chapters']==[]
    assert client.post(endpoints(book)+'/chapter-edits/batch',json=dict(payload,preview_token=p['preview_token'])).status_code==422
    assert state(store)==before
    payload['edits'][0]['text']+='\n我决定明天继续。'
    p=client.post(endpoints(book)+'/chapter-edits/preview',json=payload).json()
    assert client.post(endpoints(book)+'/chapter-edits/batch',json=dict(payload,preview_token=p['preview_token'])).status_code==200
    assert store.get('jobs',job['id'])['refresh_queue']==[1,2,3]


def test_simultaneous_duplicate_save_commits_once(author_book):
    store,client,book,job,rev=author_book;payload=request(book,rev)
    p=client.post(endpoints(book)+'/chapter-edits/preview',json=payload).json()
    payload['preview_token']=p['preview_token'];count=len(store.all('revisions'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies=list(pool.map(lambda _:client.post(endpoints(book)+'/chapter-edits/batch',json=payload),range(2)))
    assert all(r.status_code==200 for r in replies)
    assert sorted(r.json()['replayed'] for r in replies)==[False,True]
    assert len(store.all('revisions'))==count+1 and not store.all('calls')


def test_failure_after_revision_insert_rolls_back_all_changes(author_book,monkeypatch):
    store,client,book,job,rev=author_book;payload=request(book,rev)
    p=client.post(endpoints(book)+'/chapter-edits/preview',json=payload).json()
    original=type(store).revision
    def fail(self,*args,**kwargs):
        original(self,*args,**kwargs)
        raise RuntimeError('Injected transaction failure')
    monkeypatch.setattr(type(store),'revision',fail)
    before=state(store)
    with pytest.raises(RuntimeError,match='Injected'):
        client.post(endpoints(book)+'/chapter-edits/batch',json=dict(payload,preview_token=p['preview_token']))
    assert state(store)==before


def test_frontend_assets_expose_free_report_and_preview_gate(author_book):
    _,client,_,_,_=author_book
    assert client.get('/free-check.js').status_code==200
    html=client.get('/').text
    assert 'id="free-check"' in html and 'id="batch-save"' in html and 'id="batch-preview"' in html
