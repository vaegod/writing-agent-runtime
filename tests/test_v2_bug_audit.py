import json

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, new_job, response
from agent_runtime.v2.api import create_app
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.store import Conflict


def seed_repair(store, book, job, text, issues, retained=()):
    with store.tx() as db:
        book = store.get('books', book['id'], db)
        book['plan'] = dict(chapters=[dict(number=1, goal='作出选择', target_chars=len(text))])
        book['retained_issues'] = list(retained)
        revision = store.revision(db, book, [dict(number=1, text=text, complete=True)], complete=True)
    store.update_job(job['id'], stage='repair', revision=revision['id'], round=1,
                     repair_queue=[1], issues=issues)
    return revision


def test_idempotency_rejects_changed_request_instead_of_reusing_old_job(setup):
    store, settings = setup
    gateway, book, job = new_job(store, settings)
    args = (book['id'], 0, 'write', '改成悬疑故事',
            {k: v for k, v in job['budget'].items() if k.startswith(('base_', 'hard_'))},
            'test-idempotency', job['snapshot'])
    with pytest.raises(Conflict, match='幂等键'):
        store.create_job(*args)


def test_unrelated_repair_preserves_author_retained_repeat(setup):
    store, settings = setup
    block = '我收好桌上的账本，向门外走去。这一次我终于明白，真正需要改变的是我自己面对生活的选择，门外的雨一直没有停。'
    old, new = '他心里决定离开。', '他告诉我，他决定离开。'
    text = '\n'.join([block] * 3 + [old])
    seen = []
    def transport(profile, messages, output, json_mode, task):
        seen.append(task)
        if task=='repair_check':
            return response(json.dumps(dict(unapproved_change=False,preservation_quote=block,
                issue_checks=[dict(issue_id='pov',status='resolved',quote=new,preserved=True)])))
        assert task == 'repair'
        return response(json.dumps(dict(patches=[dict(before=old, after=new)])))
    gateway, book, job = new_job(store, settings, transport, count=1)
    issue = dict(id='pov', chapter=1, quote=old, category='视角', status='confirmed')
    seed_repair(store, book, job, text, [issue], [dict(quote=block, category='重复')])
    with SqliteSaver.from_conn_string(str(store.folder/'audit.sqlite')) as saver:
        Engine(store, gateway, saver).repair(dict(job_id=job['id']))
    result = store.projection(book['id'])['candidate']['chapters'][0]['text']
    assert result == '\n'.join([block] * 3 + [new])
    assert seen == ['repair','repair_check']


def test_nonexistent_retained_issue_does_not_mutate_book(setup):
    store, settings = setup
    book = store.create_book('测试', dict(premise='选择', chapter_count=1, target_chars=100))
    client = TestClient(create_app(store.root))
    result = client.post(f"/api/v2/books/{book['id']}/issues/missing/retain",
                         json=dict(expected_version=0))
    assert result.status_code == 404
    assert store.get('books', book['id'])['version'] == 0


@pytest.mark.parametrize('change', ['budget', 'scope', 'brief'])
def test_idempotency_compares_budget_scope_and_brief(setup, change):
    store, settings = setup
    gateway, book, job = new_job(store, settings)
    request = {**job['request'], 'budget': dict(job['request']['budget'])}
    if change == 'budget':
        request['budget']['hard_calls'] += 1
    elif change == 'scope':
        request['chapter_scope'] = [1]
    else:
        request['brief'] = dict(book['brief'], chapter_count=2)
    with pytest.raises(Conflict, match='幂等键'):
        store.create_job(book['id'], 0, request['kind'], request['instruction'],
                         request['budget'], 'test-idempotency', job['snapshot'],
                         request['brief'], request['chapter_scope'])


def test_identical_request_replays_after_budget_usage_and_profile_change(setup):
    store, settings = setup
    gateway, book, job = new_job(store, settings)
    store.update_job(job['id'], budget={**job['budget'], 'calls': 3, 'tokens': 1000})
    replay = store.create_job(book['id'], 999, 'write', '', job['request']['budget'],
                              'test-idempotency', {})
    assert replay['id'] == job['id']
    assert replay['budget']['calls'] == 3
    assert len(store.all('jobs')) == 1


def test_confirmed_exact_repeat_is_still_removed(setup):
    store, settings = setup
    block = '我收好桌上的账本，向门外走去。这一次我终于明白，真正需要改变的是我自己面对生活的选择，门外的雨一直没有停。'
    text = '\n'.join([block] * 3 + ['我离开了。'])
    gateway, book, job = new_job(store, settings, lambda *a: pytest.fail('exact repair needs no request'), count=1)
    seed_repair(store, book, job, text, [dict(id='repeat', chapter=1, quote=block, category='重复', status='confirmed')])
    with SqliteSaver.from_conn_string(str(store.folder/'audit.sqlite')) as saver:
        Engine(store, gateway, saver).repair(dict(job_id=job['id']))
    result = store.projection(book['id'])['candidate']['chapters'][0]['text']
    assert result == block + '\n我离开了。'


def test_retaining_queued_issue_skips_repair_without_request(setup):
    store, settings = setup
    old = '他心里决定离开。'
    gateway, book, job = new_job(store, settings, lambda *a: pytest.fail('retained repair must be skipped'), count=1)
    issue = dict(id='pov', chapter=1, quote=old, category='视角', status='confirmed')
    revision = seed_repair(store, book, job, old, [issue])
    with store.tx() as db:
        book = store.get('books', book['id'], db)
        book['issues'] = [{**issue, 'revision': revision['id']}]
        store.put('books', book['id'], book, db)
    client = TestClient(create_app(store.root))
    result = client.post(f"/api/v2/books/{book['id']}/issues/pov/retain",
                         json=dict(expected_version=book['version']))
    assert result.status_code == 200
    assert store.get('jobs', job['id'])['issues'][0]['status'] == 'retained'
    with SqliteSaver.from_conn_string(str(store.folder/'audit.sqlite')) as saver:
        Engine(store, gateway, saver).repair(dict(job_id=job['id']))
    assert store.get('jobs', job['id'])['repair_queue'] == []
    assert store.get('books', book['id'])['candidate'] == revision['id']


def test_retention_during_model_call_rejects_late_destructive_patch(setup):
    store, settings = setup
    old = '他心里决定离开。'
    client = TestClient(create_app(store.root))
    def transport(profile, messages, output, json_mode, task):
        current = store.get('books', book['id'])
        assert client.post(f"/api/v2/books/{book['id']}/issues/pov/retain",
                           json=dict(expected_version=current['version'])).status_code == 200
        return response(json.dumps(dict(patches=[dict(before=old, after='他告诉我，他决定离开。')])))
    gateway, book, job = new_job(store, settings, transport, count=1)
    issue = dict(id='pov', chapter=1, quote=old, category='视角', status='confirmed')
    revision = seed_repair(store, book, job, old, [issue])
    with store.tx() as db:
        book = store.get('books', book['id'], db)
        book['issues'] = [{**issue, 'revision': revision['id']}]
        store.put('books', book['id'], book, db)
    with SqliteSaver.from_conn_string(str(store.folder/'audit.sqlite')) as saver:
        Engine(store, gateway, saver).repair(dict(job_id=job['id']))
    assert store.get('books', book['id'])['candidate'] == revision['id']
    assert '作者已选择保留' in store.get('jobs', job['id'])['warnings'][-1]
    assert store.all('calls')[0]['status'] == 'done'
