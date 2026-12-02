"""Offline copy regressions and normal recurrence controls; no live transport."""
from copy import deepcopy
import json

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, new_job, response
from test_v2_bug_audit import seed_repair
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.quality import (
    repeated_passages, evidence_span, anchored_quote, bind_current_issues, canonical_review, locate_patch)
from agent_runtime.v2.repetition import adjacent_copies, sentence_units
from agent_runtime.v2.revision_safety import mechanical_report
from agent_runtime.v2.workflow_review import evidence


ENTRY = '我推门进来时，风铃又响了一声。'
ACTION = '我把信封压在桌角，转身拉开了那扇门。'


@pytest.mark.parametrize('separator', ['\n', '\n\n', '\r\n  \r\n', ''])
@pytest.mark.parametrize('quote', [ENTRY, '我拉开门。', ACTION, 'The door shut behind me.'])
def test_new_adjacent_copy_is_rejected_with_distinct_positions(quote, separator):
    before = '桌上放着一本杂志。\n' + quote
    after = before + separator + quote
    report = mechanical_report(before, after)
    assert not report['passed']
    row = next(r for r in report['failures'] if r['quote'] == quote)
    assert row['before_count'] == 1 and row['after_count'] == 2
    copies = adjacent_copies(after)
    assert copies[0]['occurrences'][0]['start'] < copies[0]['occurrences'][1]['start']
    for occurrence in copies[0]['occurrences']:
        assert after[occurrence['start']:occurrence['end']] == quote


@pytest.mark.parametrize('after', [
    ENTRY+'\n'+ENTRY,
    ENTRY+'\n'+ENTRY+'\n窗外停了雨。',
    ENTRY,
    ENTRY+'\n窗外停了雨。',
])
def test_existing_repeat_is_preserved_and_reduction_is_allowed(after):
    before = ENTRY+'\n'+ENTRY
    assert mechanical_report(before, after)['passed']


def test_growing_existing_repeat_is_rejected_but_format_change_is_not():
    before = ENTRY+'\n'+ENTRY
    assert not mechanical_report(before, before+'\n'+ENTRY)['passed']
    assert mechanical_report(before, ENTRY+'\r\n\r\n'+ENTRY)['passed']
    assert mechanical_report(ENTRY+'\n风停了。\n'+ENTRY, before)['passed']


NORMAL_RECURRENCES = [
    ('dialogue', '“你还会回来吗？”', '“你还会回来吗？”\n“你还会回来吗？”', ''),
    ('long-dialogue', '“我会一直等你回来，无论这场雨还要下多久。”',
        '“我会一直等你回来，无论这场雨还要下多久。”\n“我会一直等你回来，无论这场雨还要下多久。”', ''),
    ('speaker-tags', '她问：“你还会回来吗？”', '她问：“你还会回来吗？”\n她问：“你还会回来吗？”', ''),
    ('corner-quotes', '「请再等我一会儿。」', '「请再等我一会儿。」\n「请再等我一会儿。」', ''),
    ('ascii-quotes', '"I will wait for you until the last train leaves."',
        '"I will wait for you until the last train leaves."\n"I will wait for you until the last train leaves."', ''),
    ('multiline-quotation', '', '她读着信：“\n'+ENTRY+'\n'+ENTRY+'\n”', ''),
    ('emphasis', '我没有回头。', '我没有回头。\n我没有回头。', ''),
    ('vow', '我一定会等他回来。', '我一定会等他回来。我一定会等他回来。', ''),
    ('sound', '咚。', '咚。咚。咚。', ''),
    ('refrain', ACTION, '这是我刻意重复的副歌。\n'+ACTION+'\n'+ACTION, ''),
    ('rhetoric', ENTRY, '我用排比反复念着同一幅画面。\n'+ENTRY+'\n'+ENTRY, ''),
    ('echo', ENTRY, ENTRY+'\n'+ENTRY+'\n回声从墙壁间传回来。', ''),
    ('time-loop', ENTRY, '时间循环又一次重置。\n'+ENTRY+'\n'+ENTRY, ''),
    ('dream', ENTRY, '梦里总是同一个场景。\n'+ENTRY+'\n'+ENTRY, ''),
    ('memory', ENTRY, '我想起那天的画面。\n'+ENTRY+'\n'+ENTRY, ''),
    ('different-day', ENTRY, ENTRY+'\n第二天，我又来到这家店。\n'+ENTRY, ''),
    ('parallel-actions', '我推开门。', '我推开门。\n他推开门。\n她推开门。', ''),
    ('explicit-permission', ENTRY, ENTRY+'\n'+ENTRY, '保留刻意重复，其他内容照常检查。'),
    ('quoted-permission', ENTRY, ENTRY+'\n'+ENTRY, '保留“'+ENTRY+'”作为刻意重复。'),
    ('partial-negative', ENTRY, ENTRY+'\n'+ENTRY, '不要重写全文，保留刻意重复。'),
]


@pytest.mark.parametrize('name,before,after,instruction', NORMAL_RECURRENCES, ids=[c[0] for c in NORMAL_RECURRENCES])
def test_normal_intentional_recurrence_is_not_blocked_or_deleted(name, before, after, instruction):
    original = after
    assert mechanical_report(before, after, instruction=instruction)['passed']
    assert adjacent_copies(after, instruction) == []
    assert repeated_passages(dict(id='normal', chapters=[dict(number=1,text=after)]), instruction) == []
    assert after == original


@pytest.mark.parametrize('instruction', [
    '不要故意重复。', '不允许重复。', '无需保留重复。', '需要避免重复。', '删除刻意重复。',
    '保留“其他句子。”作为刻意重复。',
])
def test_negative_or_unrelated_permission_cannot_bypass_guard(instruction):
    assert not mechanical_report(ENTRY, ENTRY+'\n'+ENTRY, instruction=instruction)['passed']


def test_author_forbidding_copy_takes_precedence_over_old_refrain_context():
    before = '这是副歌。\n'+ENTRY
    assert not mechanical_report(before,before+'\n'+ENTRY,instruction='不要故意重复。')['passed']


def test_quoted_permission_does_not_authorize_copying_other_text():
    after = ENTRY+'\n'+ENTRY+'\n'+ACTION+'\n'+ACTION
    report = mechanical_report(ENTRY+'\n'+ACTION, after, instruction='保留“'+ENTRY+'”作为刻意重复。')
    assert not report['passed'] and {r['quote'] for r in report['failures']} == {ACTION}


def test_review_lead_keeps_two_occurrences_and_does_not_authorize_deletion():
    revision = dict(id='r', chapters=[dict(number=4,text='开场。\n'+ENTRY+'\n'+ENTRY)])
    original = deepcopy(revision)
    rows = repeated_passages(revision)
    assert len(rows) == 1 and rows[0]['status'] == 'pending' and rows[0]['origin'] == 'similarity'
    assert rows[0]['paragraph'] == 3
    assert rows[0]['related_evidence'] == [dict(chapter=4,paragraph=2,quote=ENTRY)]
    assert rows[0]['occurrences'] == [dict(chapter=4,paragraph=3,quote=ENTRY)]
    assert revision == original


def test_numbered_quote_selects_correct_occurrence_through_review_and_repair():
    revision = dict(id='r', chapters=[dict(number=4,text='开场。\n\n'+ENTRY+'\n  \n'+ENTRY)])
    assert evidence_span(revision,4,ENTRY) is None
    assert anchored_quote(revision,4,ENTRY,3) == 3
    assert evidence_span(revision,4,ENTRY,1) is None
    assert evidence_span(revision,4,ENTRY,True) is None
    raw = dict(chapter=4,paragraph=3,quote=ENTRY)
    original = deepcopy(raw)
    row = canonical_review(revision,dict(issues=[raw]))['issues'][0]
    assert row['paragraph'] == 3 and row['paragraph_end'] == 3
    assert bind_current_issues([row],revision)[0]['paragraph'] == 3
    assert evidence(revision,raw) == raw
    assert raw == original
    text = revision['chapters'][0]['text']
    span = locate_patch(text,ENTRY,3)
    assert text[:span[0]]+text[span[1]:] == '开场。\n\n'+ENTRY+'\n  \n'
    assert evidence(revision,dict(chapter=4,paragraph=1,quote=ENTRY)) is None
    assert sentence_units(text)[-1]['paragraph'] == 3


def test_inline_ambiguous_quote_does_not_select_a_random_occurrence():
    revision = dict(id='r', chapters=[dict(number=1,text=ENTRY+ENTRY)])
    assert evidence_span(revision,1,ENTRY,1) is None
    assert locate_patch(ENTRY+ENTRY,ENTRY,1) is None


def test_multiline_repeated_quote_uses_its_start_paragraph_not_first_match():
    block = '我拉开门。\n我走上台阶。'
    revision = dict(id='r',chapters=[dict(number=1,text=block+'\n'+block)])
    assert evidence_span(revision,1,block) is None
    assert evidence_span(revision,1,block,3) == dict(start=3,end=4,quote=block)
    current = bind_current_issues([dict(chapter=1,paragraph=3,paragraph_end=99,quote=block)],revision)[0]
    assert (current['paragraph'],current['paragraph_end']) == (3,4)


def test_paragraph_hint_cannot_manufacture_a_missing_quote():
    revision = dict(id='r',chapters=[dict(number=1,text='原文。\n'+ENTRY)])
    raw = dict(chapter=1,paragraph=2,quote='原稿里没有的句子。')
    checked = canonical_review(revision,dict(issues=[raw]))['issues'][0]
    assert checked['quote'] == raw['quote']
    assert evidence_span(revision,1,checked['quote'],2) is None


def test_real_repair_stage_blocks_copy_before_semantic_validation(setup):
    store, settings = setup
    old = '他盯着那页纸，手指用力到指节发白。'
    body = '我推开咖啡馆的门。\n'+old+'\n'+ENTRY
    calls = []
    def transport(profile,messages,output,json_mode,task):
        calls.append(task)
        assert task == 'repair', '新增重复应在购买语义验收之前拦住'
        return response(json.dumps(dict(patches=[dict(before=old,after=ENTRY)])))
    gateway, book, job = new_job(store,settings,transport,count=1)
    issue = dict(id='edit',chapter=1,paragraph=2,quote=old,category='作者要求',origin='author',
        status='confirmed',reason='修改这一处入场前动作',suggestion='修改这一处入场前动作')
    baseline = seed_repair(store,book,job,body,[issue])
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    current = store.get('jobs',job['id'])
    assert calls == ['repair']
    assert current['revision'] == baseline['id']
    assert store.get('revisions',current['revision'])['chapters'][0]['text'] == body
    assert '相邻原样叙述' in current['failed_repairs']['1']['reason']
    assert current['repair_partial']['text'].count(ENTRY) == 2
    assert store.get('books',book['id'])['accepted'] is None


@pytest.mark.parametrize('kind',['compliance','review'])
@pytest.mark.parametrize('primary,secondary',[(3,2),(2,3)])
def test_real_review_stage_keeps_numbered_secondary_repeated_evidence(setup,kind,primary,secondary):
    store, settings = setup
    body = '我站在门口。\n'+ENTRY+'\n'+ENTRY
    calls = []
    def transport(profile,messages,output,json_mode,task):
        calls.append(task)
        if task == 'pov_review':
            return response(json.dumps(dict(issues=[],chapter_checks=[dict(chapter=1,pov='pass',quote_paragraph=1,
                segments=[dict(start=1,end=3,source='direct',source_key='1:direct:1',quote_paragraph=1)])])))
        assert task == kind
        return response(json.dumps(dict(issues=[dict(chapter=1,paragraph=primary,quote=ENTRY,category='重复',
            reason='两个相邻位置出现同一句入场动作',suggestion='核对第二处',certainty='clear',protected=False,
            defect_type='replayed_event',related_evidence=[dict(chapter=1,paragraph=secondary,quote=ENTRY)])])))
    gateway, book, job = new_job(store,settings,transport,count=1)
    baseline = seed_repair(store,book,job,body,[])
    store.update_job(job['id'],kind=kind,stage='review')
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).review(dict(job_id=job['id']))
    current = store.get('jobs',job['id'])
    issue = next(i for i in current['issues'] if i.get('origin')=='model' and i.get('quote')==ENTRY)
    assert issue['paragraph'] == primary and issue['status'] != 'invalid'
    assert issue['related_evidence'] == [dict(chapter=1,paragraph=secondary,quote=ENTRY)]
    assert current['revision'] == baseline['id'] and calls[0] == kind
    assert set(calls) <= {kind,'pov_review'}


@pytest.mark.parametrize('intro,instruction', [
    ('回声从墙壁间传回来。', ''),
    ('这是循环中的同一个瞬间。', ''),
    ('风铃悬在门边。', '保留“'+ENTRY+'”作为刻意重复。'),
])
def test_actual_repair_allows_deliberate_recurrence_without_deleting_it(setup,intro,instruction):
    store, settings = setup
    old = '这个地方需要体现第二次出现。'
    body = intro+'\n'+ENTRY+'\n'+old
    expected = intro+'\n'+ENTRY+'\n'+ENTRY
    calls = []
    def transport(profile,messages,output,json_mode,task):
        calls.append(task)
        payload = json.loads(messages[-1]['content'])
        if task == 'repair':
            return response(json.dumps(dict(patches=[dict(before=old,after=ENTRY)])))
        assert task == 'repair_check'
        return response(json.dumps(dict(unapproved_change=False,preservation_quote=intro,
            request_checks=[dict(request_id=r['id'],status='resolved',preserved=True,no_regression=True,
                quote=expected,reason='保留原有声音及刻意复现') for r in payload['修订任务']])))
    gateway, book, job = new_job(store,settings,transport,count=1)
    issue = dict(id='echo',chapter=1,paragraph=3,quote=old,category='作者要求',origin='author',
        status='confirmed',reason='完成此处复现',suggestion='完成此处复现')
    baseline = seed_repair(store,book,job,body,[issue])
    store.update_job(job['id'],instruction=instruction)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    current = store.get('jobs',job['id'])
    assert current['revision'] != baseline['id']
    assert store.get('revisions',current['revision'])['chapters'][0]['text'] == expected
    assert calls == ['repair','repair_check']
    assert store.get('books',book['id'])['accepted'] is None


LONG_REFRAIN = '我收好桌上的账本，向门外走去。这一次我终于明白，真正需要改变的是我自己面对生活的选择，门外的雨一直没有停。'


@pytest.mark.parametrize('intro,instruction', [
    ('这是我刻意重复的副歌。', ''),
    ('风从门外吹进来。', '保留“'+LONG_REFRAIN+'”作为刻意重复。'),
])
def test_mislabeled_intentional_refrain_is_never_auto_collapsed_or_sent_to_model(setup,intro,instruction):
    store, settings = setup
    body = intro+'\n'+'\n'.join([LONG_REFRAIN]*3)
    def transport(*args):
        pytest.fail('正常副歌无需购买修订或验收')
    gateway, book, job = new_job(store,settings,transport,count=1)
    issue = dict(id='wrong-repeat',chapter=1,paragraph=2,quote=LONG_REFRAIN,category='重复',
        origin='model',status='confirmed',reason='模型误报为完整段落重复',defect_type='replayed_event')
    baseline = seed_repair(store,book,job,body,[issue])
    store.update_job(job['id'],instruction=instruction)
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    current = store.get('jobs',job['id'])
    assert current['revision'] == baseline['id']
    assert store.get('revisions',current['revision'])['chapters'][0]['text'] == body
    assert current['issues'][0]['status'] == 'dismissed' and current['issues'][0]['advisory']
    assert store.all('calls') == []


def test_explicit_author_request_can_remove_a_previously_deliberate_refrain(setup):
    store, settings = setup
    intro = '这是我刻意重复的副歌。'
    body = intro+'\n'+'\n'.join([LONG_REFRAIN]*3)
    def transport(*args):
        pytest.fail('已明确授权的整段重复删除可离线完成')
    gateway, book, job = new_job(store,settings,transport,count=1)
    issue = dict(id='remove',chapter=1,paragraph=2,quote=LONG_REFRAIN,category='重复',
        origin='model',status='confirmed',reason='完整段落重复',defect_type='replayed_event')
    baseline = seed_repair(store,book,job,body,[issue])
    store.update_job(job['id'],instruction='删除刻意重复的副歌，保留一次。')
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    current = store.get('jobs',job['id'])
    assert current['revision'] != baseline['id']
    assert store.get('revisions',current['revision'])['chapters'][0]['text'] == intro+'\n'+LONG_REFRAIN
    assert store.all('calls') == []
