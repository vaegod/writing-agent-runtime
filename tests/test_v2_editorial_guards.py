import copy
import pytest
from fastapi.testclient import TestClient
from test_v2_runtime import setup, supported_result
from test_v2_editorial_acceptance import prepared, audit
from agent_runtime.v2.api import create_app
from agent_runtime.v2.editorial import acceptance_state, checked_audit, plan_problems, progression_context
from agent_runtime.v2.continuity import chapter_sources, source_index
from agent_runtime.v2.store import Conflict


@pytest.mark.parametrize('failure', ['missing_chapter','blank','unfinished','duplicate','under','over','chapter_limit'])
def test_no_editor_label_can_pass_incomplete_or_out_of_contract_manuscript(setup, failure):
    _, book, revision = prepared(setup)
    book, revision = copy.deepcopy(book), copy.deepcopy(revision)
    if failure == 'missing_chapter': book['brief']['chapter_count'] = 10
    if failure == 'blank': revision['chapters'][0]['text'] = ' '
    if failure == 'unfinished': revision['chapters'][0]['complete'] = False
    if failure == 'duplicate': revision['chapters'].append(copy.deepcopy(revision['chapters'][0]))
    if failure == 'under': book['brief']['target_chars'] = 12000
    if failure == 'over': book['brief']['max_total_chars'] = 1
    if failure == 'chapter_limit': book['brief'].update(chapter_min_chars=100,chapter_max_chars=200)
    with pytest.raises(ValueError, match='不能验收'): checked_audit(book, revision, audit(revision))
    assert acceptance_state(book, revision)['state'] == 'blocked'


@pytest.mark.parametrize('change', ['target','requirement','epoch','current_review','text_without_cached_hash'])
def test_new_requirements_and_review_evidence_expire_old_pass_even_without_new_revision(setup, change):
    store, book, revision = prepared(setup)
    store.books.editorial_review(book['id'],book['version'],revision['id'],audit(revision))
    book = store.get('books',book['id'])
    if change == 'target': book['editorial_targets'] = [dict(id='later',reason='新要求')]
    if change == 'requirement': book['review_requirements'] = [dict(id='later',reason='新要求')]
    if change == 'epoch': book['review_epoch'] = 1
    if change == 'current_review': book['quality_report'] = dict(revision=revision['id'],verifications=[dict(status='uncertain')])
    if change == 'text_without_cached_hash': revision['chapters'][0]['text']='我在楼上，没有推她。'
    assert acceptance_state(book,revision)['state'] == 'pending'


def test_review_creation_invalidates_pass_and_idempotency_does_not_increment_twice(setup):
    store, book, revision = prepared(setup)
    store.books.editorial_review(book['id'],book['version'],revision['id'],audit(revision))
    book=store.get('books',book['id']);old=store.all('jobs')[0]
    budget={k:v for k,v in old['budget'].items() if k.startswith(('base_', 'hard_'))}
    args=(book['id'],book['version'],'review','核对当前知情范围',budget,'new-review-contract',old['snapshot'])
    targets=[dict(chapter=1,source_revision=revision['id'],quote='我在楼下，没有推她。',reason='核对叙述者的位置')]
    job=store.create_job(*args,verification_targets=targets)
    current=store.get('books',book['id'])
    assert current['review_epoch']==1 and len(current['review_requirements'])==1
    assert acceptance_state(current,revision)['state']=='pending'
    assert store.create_job(*args,verification_targets=targets)['id']==job['id']
    assert store.get('books',book['id'])['review_epoch']==1
    store.control(job['id'],'cancel')
    assert acceptance_state(store.get('books',book['id']),revision)['state']=='pending'


def test_normal_adoption_requires_current_pass_and_override_records_author_choice(setup):
    store, book, revision=prepared(setup)
    client=TestClient(create_app(store.root))
    url=f"/api/v2/books/{book['id']}/proposals/{revision['id']}/adopt"
    assert client.post(url,json=dict(expected_version=book['version'])).status_code==409
    assert client.post(url,json=dict(expected_version=book['version'],mode='author_override',reason=' ')).status_code==409
    result=client.post(url,json=dict(expected_version=book['version'],mode='author_override',reason='作者接受未核验状态，选择当前完整稿'))
    assert result.status_code==200
    current=store.get('books',book['id'])
    assert current['adoption_history'][-1]['mode']=='author_override'
    assert current['adoption_history'][-1]['acceptance']['state']=='pending'
    assert acceptance_state(current,revision)['state']=='pending'


def test_reviewed_adoption_records_fresh_acceptance(setup):
    store, book, revision=prepared(setup)
    store.books.editorial_review(book['id'],book['version'],revision['id'],audit(revision))
    book=store.get('books',book['id'])
    result=store.adopt(book['id'],revision['id'],book['version'])
    assert result['adoption_history'][-1]['mode']=='reviewed'
    assert result['adoption_history'][-1]['acceptance']['state']=='passed'


@pytest.mark.parametrize('problem',['unfinished','over'])
def test_author_override_never_bypasses_completeness_or_explicit_hard_limit(setup,problem):
    store, book, revision=prepared(setup)
    with store.tx() as db:
        if problem=='unfinished':
            revision['chapters'][0]['complete']=False
            store.put('revisions',revision['id'],revision,db)
        else:
            current=store.get('books',book['id'],db);current['brief']['max_total_chars']=1
            store.put('books',book['id'],current,db)
    with pytest.raises(Conflict):store.adopt(book['id'],revision['id'],book['version'],author_override=True,override_reason='不能用原因绕过硬要求')


@pytest.mark.parametrize('checks',[None,[],[dict(status='supported')],[dict(outcome='离婚',subject='妻子',prerequisites='达成协议',established_chapters=[99],status='supported')]])
def test_missing_or_unlocated_causal_support_is_never_ready(checks):
    plan=dict(chapters=[dict(number=1,goal='协商')],causal_checks=checks)
    assert plan_problems(plan,dict(chapter_count=1))


def test_middle_sources_are_saved_deduplicated_and_stale_or_future_sources_are_excluded(setup):
    store, book, old=prepared(setup)
    text='我走进房间。\n'+'\n'.join('我看见第%d盏灯。'%n for n in range(10))+'\n我决定离婚，保存了当天的监控。\n'+'\n'.join('我收好第%d本书。'%n for n in range(10))+'\n我关上门。'
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        first=store.revision(db,current,[dict(number=1,text=text,complete=True)],complete=True)
        second=store.revision(db,current,first['chapters'],[],complete=True)
        assert db.execute('SELECT count(*) FROM continuity_sources').fetchone()[0]==2
    hydrated=store.get('revisions',second['id'])
    assert any('我决定离婚' in r['quote'] for r in hydrated['continuity_sources'])
    ctx=progression_context(hydrated,before=2)
    assert any('我决定离婚' in r['quote'] for r in ctx[0]['anchors'])
    assert progression_context(hydrated,before=1)==[]
    hydrated['chapters'][0]['text']='我没有决定离婚。我收到了新的短信。'
    rows=source_index(hydrated)
    assert all(r['quote'] in hydrated['chapters'][0]['text'] for r in rows)
    assert all(r['semantic_status']=='source_excerpt' for r in rows)
    assert any('没有决定' in r['quote'] for r in rows)


def test_projection_reads_only_current_book_history_metadata(setup,monkeypatch):
    store,book,revision=prepared(setup)
    original=store.all
    def guard(table):
        assert table!='revisions','作品页不应加载所有作品的历史正文'
        return original(table)
    monkeypatch.setattr(store,'all',guard)
    view=store.projection(book['id'])
    assert [r['id'] for r in view['versions']]==[revision['id']]
    assert 'continuity_sources' not in view['versions'][0]


def test_index_backfill_does_not_change_manuscript_version_or_acceptance(setup):
    store,book,revision=prepared(setup)
    store.books.editorial_review(book['id'],book['version'],revision['id'],audit(revision))
    before=store.get('books',book['id'])
    with store.tx() as db:
        db.execute('DELETE FROM continuity_sources')
        assert store.revisions.index_sources(db,revision)==1
    after=store.get('books',book['id'])
    assert after==before and acceptance_state(after,revision)['state']=='passed'
    assert store.get('revisions',revision['id'])['hash']==revision['hash']
