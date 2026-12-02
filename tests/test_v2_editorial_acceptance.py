import copy
import json
import pytest
from fastapi.testclient import TestClient
from test_v2_runtime import setup, new_job, response, supported_result
from test_v2_bug_audit import seed_repair
from agent_runtime.v2.api import create_app
from agent_runtime.v2.editorial import DIMENSIONS, acceptance_state, checked_audit, progression_context
from agent_runtime.v2.repair_policy import revision_outcome
from agent_runtime.v2.store import Conflict


def prepared(setup):
    store, settings = setup
    _, book, job = new_job(store, settings, count=1)
    source = seed_repair(store, book, job, '我在楼下，没有推她。', [])
    store.update_job(job['id'], status='cancelled')
    with store.tx() as db:
        current = store.get('books', book['id'], db)
        current['brief']['target_chars'] = len(source['chapters'][0]['text'])
        current['plan']['causal_checks'] = supported_result()
        store.put('books', book['id'], current, db)
    book = store.get('books', book['id'])
    return store, book, source


def audit(revision):
    evidence = [dict(chapter=1, quote='我在楼下，没有推她。')]
    return dict(reviewer='测试编辑', summary='逐章核对结果',
        chapters=[dict(chapter=1, status='pass', reason='亲历叙述', evidence=evidence)],
        dimensions=[dict(name=name, status='pass', reason='已按当前全文核对', evidence=evidence) for name in sorted(DIMENSIONS)],
        issue_decisions=[])


def test_acceptance_expires_after_metadata_plan_body_or_new_issue(setup):
    store, book, revision = prepared(setup)
    store.books.editorial_review(book['id'], book['version'], revision['id'], audit(revision))
    current = store.get('books', book['id'])
    assert acceptance_state(current, revision)['state'] == 'passed'
    for field in ('brief', 'plan', 'issues'):
        changed = copy.deepcopy(current)
        if field == 'issues': changed[field].append(dict(id='new', reason='新发现的问题'))
        else: changed[field]['changed'] = True
        assert acceptance_state(changed, revision)['state'] == 'pending'
    changed = {**revision, 'lead': '新的导语'}
    assert acceptance_state(current, changed)['state'] == 'pending'
    changed = {**revision, 'hash': 'new-text-hash'}
    assert acceptance_state(current, changed)['state'] == 'pending'


@pytest.mark.parametrize('missing', ['chapters', 'dimensions'])
def test_empty_or_partial_editorial_review_cannot_pass(setup, missing):
    _, book, revision = prepared(setup)
    data = audit(revision); data[missing] = []
    with pytest.raises(ValueError): checked_audit(book, revision, data)


def test_wrong_version_quote_cannot_certify_repair(setup):
    _, book, revision = prepared(setup)
    data = audit(revision)
    data['chapters'][0]['evidence'] = [dict(chapter=1, quote='她被强制送进精神病院。')]
    with pytest.raises(ValueError, match='引文'): checked_audit(book, revision, data)


def test_unresolved_uncertain_and_retained_verdicts_do_not_pass(setup):
    _, book, revision = prepared(setup)
    for status, result in [('needs_change', 'blocked'), ('uncertain', 'pending')]:
        data = audit(revision); data['dimensions'][0]['status'] = status
        assert checked_audit(book, revision, data)['state'] == result
    book['editorial_targets'] = [dict(id='old')]
    data = audit(revision)
    with pytest.raises(ValueError, match='逐项'): checked_audit(book, revision, data)
    data['issue_decisions'] = [dict(id='old', status='retained', reason='保留意见不等于修复',
        evidence=dict(chapter=1, quote='我在楼下，没有推她。'))]
    assert checked_audit(book, revision, data)['state'] == 'pending'


def test_atomic_revision_preserves_formal_draft_and_rejects_stale_source(setup):
    store, book, old = prepared(setup)
    with store.tx() as db:
        current = store.get('books', book['id'], db); current['accepted'] = old['id']
        current['issues'] = [dict(id='old-issue', chapter=1, quote='我在楼下，没有推她。', revision=old['id'])]
        current['quality_report'] = dict(verifications=[dict(issue_id='author-required', chapter=1,
            category='作者要求', status='uncertain', reason='引文错误尚未验收', source_revision=old['id'])])
        store.put('books', book['id'], current, db)
    plan = dict(title='修后标题', lead='导语', ending='澄清指责', narrator_name='林晚',
                causal_checks=supported_result(), chapters=[dict(number=1, goal='澄清事实', target_chars=100)])
    candidate = store.books.editorial_revision(book['id'], book['version'], old['id'], '修后标题', '新导语', plan,
        [dict(number=1, text='我在楼下，没有推她。')])
    current = store.get('books', book['id'])
    assert current['accepted'] == old['id'] and current['candidate'] == candidate['id']
    assert current['plan']['ending'] == '澄清指责' and candidate['title'] == '修后标题'
    assert current['editorial_targets'][0]['id'] == 'old-issue' and current['memory_dirty']
    assert {i['id'] for i in current['editorial_targets']} == {'old-issue', 'author-required'}
    assert candidate['facts'] == [] and acceptance_state(current, candidate)['state'] == 'pending'
    with pytest.raises(Conflict, match='来源'):
        store.books.editorial_revision(book['id'], current['version'], old['id'], '标题', '', plan,
            [dict(number=1, text='我看完录像。')])
    assert store.get('books', book['id'])['candidate'] == candidate['id']


def test_confirmed_defect_remains_incomplete_until_verified():
    issue = dict(id='bad', chapter=2, status='confirmed', reason='同一决定重复演出')
    job = dict(issues=[issue])
    assert revision_outcome(job)['state'] == 'incomplete'
    job['quality_report'] = dict(verifications=[dict(issue_id='bad', chapter=2, status='resolved')])
    assert revision_outcome(job)['state'] == 'ready'


def test_source_progress_survives_missing_extracted_events():
    r = dict(chapters=[dict(number=1, text='我走进房间。\n我提出离婚。'), dict(number=2, text='他收到协议。')], facts=[])
    rows = progression_context(r, before=2)
    assert len(rows) == 1 and '我提出离婚。' in rows[0]['ending']


def test_editorial_review_api_records_assistant_origin_without_adopting(setup):
    store, book, revision = prepared(setup)
    client = TestClient(create_app(store.root))
    data = audit(revision)
    result = client.post(f"/api/v2/books/{book['id']}/editorial-reviews",
        json=dict(expected_version=book['version'], revision=revision['id'], **data))
    assert result.status_code == 200, result.text
    assert result.json()['origin'] == 'assisted_editorial_review'
    assert client.get(f"/api/v2/books/{book['id']}/acceptance").json()['state'] == 'passed'
    assert store.get('books', book['id'])['accepted'] is None


@pytest.mark.parametrize('complete', [True, False])
def test_valid_main_coverage_is_reused_and_missing_coverage_is_batched(setup, complete):
    from langgraph.checkpoint.sqlite import SqliteSaver
    from agent_runtime.v2.engine import Engine
    store, settings = setup
    calls = []
    def transport(profile, messages, output, json_mode, task):
        payload = json.loads(messages[-1]['content'])
        calls.append((task, [c['chapter'] for c in payload['正文']]))
        rows = []
        for c in payload['正文']:
            if task == 'review' and not complete and c['chapter'] != 1:
                continue
            q = c['paragraphs'][0]['text']
            rows.append(dict(chapter=c['chapter'], pov='pass', quote=q, reason='第一人称在场',
                segments=[dict(start=1, end=len(c['paragraphs']), source='direct', quote=q, source_quote=q)]))
        return response(json.dumps(dict(issues=[], chapter_checks=rows, verifications=[])))
    gateway, book, job = new_job(store, settings, transport, count=7)
    with store.tx() as db:
        book = store.get('books', book['id'], db)
        book['plan'] = dict(narrator_name='林晚', chapters=[dict(number=n, goal=f'事件{n}', target_chars=100) for n in range(1,8)])
        revision = store.revision(db, book, [dict(number=n, text=f'我走进第{n}间房。' + '字'*85 + '。', complete=True) for n in range(1,8)], complete=True)
        revision['impacts'] = [dict(chapter=n) for n in range(2,8)]
        store.put('revisions', revision['id'], revision, db)
    store.update_job(job['id'], kind='review', stage='review', revision=revision['id'])
    with SqliteSaver.from_conn_string(str(store.folder/'batch.sqlite')) as saver:
        Engine(store, gateway, saver).review(dict(job_id=job['id']))
    specialists = [scope for task, scope in calls if task == 'pov_review']
    assert specialists == ([] if complete else [[2,3,4], [5,6,7]])
    assert all(c['pov'] == 'pass' for c in store.get('jobs', job['id'])['quality_report']['coverage'])


def test_outline_cannot_advance_with_declared_unsupported_outcome(setup):
    from agent_runtime.v2.job_service import JobService, DecisionCommand
    store, settings = setup
    gateway, book, job = new_job(store, settings, count=1)
    with store.tx() as db:
        book = store.get('books', book['id'], db)
        book['plan'] = dict(chapters=[dict(number=1, goal='建立前提', target_chars=100)],
            causal_checks=[dict(outcome='强制住院', subject='婆婆', prerequisites='', established_by='', status='uncertain')])
        store.put('books', book['id'], book, db)
    store.update_job(job['id'], status='waiting_author', stage='approve')
    with pytest.raises(Conflict, match='前提'):
        JobService(store).decide(job['id'], DecisionCommand('approve_outline', book['version']))
    assert store.get('jobs', job['id'])['stage'] == 'approve'


@pytest.mark.parametrize('source', [1, 2, 999, True])
def test_compact_coverage_references_only_current_existing_source(source):
    from agent_runtime.v2.quality import coverage_report
    text = '我走进病房。\n张医生写完病历。'
    revision = dict(id='current', chapters=[dict(number=1, text=text)])
    row = dict(chapter=1, pov='pass', quote='我走进病房。',
        segments=[dict(start=1, end=2, source='direct', quote_paragraph=2, source_paragraph=source)])
    result = coverage_report(revision, dict(chapter_checks=[row]), [], require_segments=True)
    assert result[0]['pov'] == ('pass' if type(source) is int and source == 1 else 'unchecked')
