import json

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from test_v2_runtime import setup, response
from test_v2_editorial_acceptance import prepared
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.editorial import acceptance_state, DIMENSIONS


@pytest.mark.parametrize('text', ['今天是我们约好见面的日子。', '等我们再次到办公室时，交接已开始。',
    '他和我下了车，走到店门口。'])
def test_presence_cues_cover_agreed_meetings_return_visits_and_getting_out_of_a_car(text):
    from agent_runtime.v2.quality import source_candidates
    revision = dict(chapters=[dict(number=1, text=text)])
    assert source_candidates(revision)[0]['candidates']['direct'] == [1]


@pytest.mark.parametrize('valid_retry', [True, False, None, 'quote'])
def test_invalid_source_reference_has_one_bounded_recheck_without_changing_body(setup, valid_retry):
    store, book, old = prepared(setup)
    text = '风很大。\n我走进登记大厅。'
    with store.tx() as db:
        current = store.get('books', book['id'], db)
        current['brief']['target_chars'] = len(text.replace('\n', ''))
        revision = store.revision(db, current, [dict(number=1, text=text, complete=True)], [], 'test', True)
    calls = []

    def transport(profile, messages, output, json_mode, task):
        payload = json.loads(messages[-1]['content'])
        calls.append(task)
        if task == 'manuscript_audit':
            evidence = [dict(chapter=1, quote='我走进登记大厅。')]
            return response(json.dumps(dict(summary='亲历场景已核对', chapters=[dict(chapter=1,
                status='pass', reason='现场亲历', evidence=evidence)],
                dimensions=[dict(name=n, status='pass', reason='全文已核对', evidence=evidence)
                    for n in sorted(DIMENSIONS)], issue_decisions=[])))
        assert task in {'review', 'pov_review'}
        retry = '当前来源原文' in payload
        if retry:
            sources = payload['当前来源原文'][0]['sources']['direct']
            assert sources == [dict(paragraph=2, text='我走进登记大厅。')]
            example = payload['JSON_CONTRACT']['chapter_checks'][0]['segments'][0]
            assert example['source_quote'] == '我走进登记大厅。'
            assert 'source_paragraph' not in example
            if valid_retry is None:
                return response(json.dumps(dict(chapter_checks=[])))
        row = dict(chapter=1, pov='pass', quote_paragraph=1, reason='亲历场景', segments=[
            dict(start=1, end=2, source='direct', quote_paragraph=1,
                source_paragraph=2 if retry and valid_retry else 1)])
        if retry and valid_retry == 'quote':
            row['segments'][0].pop('source_paragraph')
            row['segments'][0]['source_quote'] = '我走进登记大厅。'
        return response(json.dumps(dict(issues=[], chapter_checks=[row], verifications=[])))

    gateway = Gateway(store, setup[1], transport)
    book = store.get('books', book['id'])
    job = store.create_job(book['id'], book['version'], 'review', '核对当前全文',
        dict(base_calls=8, hard_calls=8, base_tokens=100000, hard_tokens=500000, hard_cost=None),
        'bounded-source-check', snapshot(store.root, gateway.defaults()))
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine = Engine(store, gateway, saver)
        engine.review(dict(job_id=job['id']))
        engine.finish(dict(job_id=job['id']))
    assert calls == ['review', 'pov_review', 'pov_review'] + (
        ['pov_review'] if valid_retry is None else ['manuscript_audit'] if valid_retry else [])
    current = store.get('books', book['id'])
    latest = store.get('revisions', current['candidate'])
    assert latest['chapters'][0]['text'] == text
    assert current['accepted'] is None
    assert acceptance_state(current, latest)['state'] == ('passed' if valid_retry else 'pending')
