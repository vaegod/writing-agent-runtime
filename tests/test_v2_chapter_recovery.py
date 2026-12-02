import json
from copy import deepcopy

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from fastapi.testclient import TestClient
from test_v2_runtime import setup, new_job, response, fake
from test_v2_bug_audit import seed_repair
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.store import digest, Conflict
from agent_runtime.v2.job_service import JobService, DecisionCommand
from agent_runtime.v2.api import create_app
from agent_runtime.v2.lifecycle import TERMINAL, RUNNABLE
from agent_runtime.v2.repair_policy import (normalize_dialogue_quotes, quote_errors,
    chapter_instruction, scoped_issues, failed_chapters, begin_supplement, revision_outcome)


@pytest.mark.parametrize('text,expected', [
    ('“瑶瑶……瑶瑶……"', '“瑶瑶……瑶瑶……”'),
    ('他说：“不要推我！"\n我站着没动。', '他说：“不要推我！”\n我站着没动。'),
    ('"别推我……”', '“别推我……”'),
    ('“她说‘不行’，我没再问。”', '“她说‘不行’，我没再问。”'),
    ('“我说：“不要推我！"', '“我说：“不要推我！”'),
    ('"API value”', '"API value”'),
])
def test_only_existing_unambiguous_quote_pairs_are_normalized(text, expected):
    fixed, edits = normalize_dialogue_quotes(text)
    assert fixed == expected
    assert normalize_dialogue_quotes(fixed)[0] == fixed
    assert (text != fixed) == bool(edits)


def test_missing_quote_is_not_invented_and_middle_damage_is_detected():
    text = '“我不走。\n我走到门口。'
    assert normalize_dialogue_quotes(text) == (text, [])
    assert quote_errors(text) == 1
    assert quote_errors('“缺了一半。\n“后一句完整。”') == 1
    assert quote_errors('“完整。”\n"完整。"') == 0


def test_chapter_requirements_keep_global_constraints_without_other_chapter_tasks():
    instruction = '保留身份和结局。\n1. 第1章修正录像时间。\n2. 第6、7章删除医生重复到场。\n3. 第8章整理财产。\n全文10章，上限18000字。'
    focused = chapter_instruction(instruction, 7)
    assert '医生重复' in focused and '录像时间' not in focused and '整理财产' not in focused
    assert '保留身份' in focused and '上限18000' in focused
    issue = dict(id='a',origin='author',reason=instruction,suggestion=instruction)
    original = deepcopy(issue)
    assert scoped_issues([issue],instruction,7)[0]['reason'] == focused
    assert issue == original
    assert chapter_instruction('第2至4章修正对话。\n通用要求。',3).startswith('第2至4章')
    assert chapter_instruction('第2至4章修正对话。\n通用要求。',7) == '通用要求。'
    assert chapter_instruction('他在第7章之前离开。',1) == '他在第7章之前离开。'


def author_issue(instruction='修改错误台词。'):
    return dict(id='author',chapter=1,paragraph=1,quote='我说：“旧台词。”',
                category='作者要求',reason=instruction,suggestion=instruction,status='confirmed',origin='author')


def accepted_check(payload):
    after = payload.get('修改后') or '\n'.join(r['text'] for r in payload['修改后段落'])
    return response(json.dumps(dict(unapproved_change=False,preservation_quote=after,
        issue_checks=[dict(issue_id=i['id'],status='resolved',preserved=True,quote=after,reason='已修正台词。')
                      for i in payload['有效问题']],dependency_checks=[])))


def test_normalized_author_patch_is_semantically_verified_and_traceable(setup):
    store,settings=setup
    tasks=[]
    def transport(profile,messages,output,json_mode,task):
        tasks.append(task)
        p=json.loads(messages[-1]['content'])
        if task=='repair':return response(json.dumps(dict(patches=[dict(before='旧台词',after='新台词')])))
        if task=='repair_check':return accepted_check(p)
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=1)
    source='我说：“旧台词。”'
    seed_repair(store,b,j,source,[author_issue()])
    with SqliteSaver.from_conn_string(str(store.folder/'test.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        engine.repair(dict(job_id=j['id']))
    assert tasks==['repair','repair_check']
    current=store.get('jobs',j['id'])
    assert current.get('unapplied_author_requests',[])==[]
    assert current['repair_validations'][-1]['applied'] is True
    assert store.get('revisions',current['revision'])['chapters'][0]['text']=='我说：“新台词。”'


def test_mixed_quotes_on_replacement_are_repaired_before_acceptance(setup):
    store,settings=setup
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content'])
        if task=='repair':return response(json.dumps(dict(patches=[dict(before='“旧台词。”',after='“新台词。"')])))
        if task=='repair_check':return accepted_check(p)
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=1)
    seed_repair(store,b,j,'我说：“旧台词。”',[author_issue()])
    with SqliteSaver.from_conn_string(str(store.folder/'test.sqlite')) as saver:
        Engine(store,gateway,saver).repair(dict(job_id=j['id']))
    current=store.get('jobs',j['id'])
    assert store.get('revisions',current['revision'])['chapters'][0]['text']=='我说：“新台词。”'
    assert any(e['kind']=='dialogue_quotes_normalized' for e in store.events(j['id'],0))


def test_unavailable_author_acceptance_is_pending_even_when_patch_saved(setup):
    store,settings=setup
    def transport(profile,messages,output,json_mode,task):
        if task=='repair':return response(json.dumps(dict(patches=[dict(before='旧台词',after='新台词')])))
        if task=='repair_check':return response('bad-json')
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=1)
    seed_repair(store,b,j,'我说：“旧台词。”',[author_issue()])
    with SqliteSaver.from_conn_string(str(store.folder/'test.sqlite')) as saver:
        Engine(store,gateway,saver).repair(dict(job_id=j['id']))
    current=store.get('jobs',j['id'])
    assert store.get('revisions',current['revision'])['chapters'][0]['text']=='我说：“新台词。”'
    assert revision_outcome(current)['state']=='review_pending'
    assert current['pending_repair_checks']


def test_failed_explicit_supplement_stops_without_full_review_or_repeat_billing(setup):
    store,settings=setup
    tasks=[]
    payloads=[]
    def transport(profile,messages,output,json_mode,task):
        tasks.append(task);p=json.loads(messages[-1]['content']);payloads.append(p)
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=1)
    source=seed_repair(store,b,j,'我说：“旧台词。”',[author_issue()])
    store.update_job(j['id'],round=2)
    granted=store.get('jobs',j['id'])
    begin_supplement(granted,[1])
    store.update_job(j['id'],**{k:granted[k] for k in
        ('supplement_scope','supplement_attempts','repair_queue','issues','stage','notice')})
    with SqliteSaver.from_conn_string(str(store.folder/'test.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        engine.repair(dict(job_id=j['id']))
        engine.repair(dict(job_id=j['id']))  # No progress: stop before buying a full review.
        current=store.get('jobs',j['id'])
        assert current['supplement_scope']==[1] and current['supplement_attempts']=={'1':1}
        before=len(store.all('calls'))
        engine.repair(dict(job_id=j['id']))  # replays saved attempt without billing
        assert len(store.all('calls'))==before
    current=store.get('jobs',j['id'])
    assert current['status']=='revision_incomplete'
    assert current['revision_result']['state']=='incomplete'
    assert failed_chapters(current)==[]
    assert tasks.count('review')==0
    assert tasks.count('repair')==1
    assert current['automatic_stop']['code']=='no_verified_progress'
    assert current['revision']==source['id']
    assert '最后一次定向补救' in [p for p in payloads if '编辑意见' in p][-1]['任务']
    contract=[p for p in payloads if '编辑意见' in p][-1]['JSON_CONTRACT']
    assert 'replacement' not in contract and 'source_hash' not in contract
    assert 'unresolved_requests' in contract
    assert current['status'] in TERMINAL and current['status'] not in RUNNABLE
    assert store.get('books',b['id'])['accepted'] is None


def test_recover_legacy_ready_job_preserves_revision_budget_and_unrelated_chapters(setup):
    store,settings=setup
    gateway,b,j=new_job(store,settings,count=1)
    source=seed_repair(store,b,j,'我说：“旧台词。”',[author_issue()])
    store.update_job(j['id'],status='candidate_ready',stage='finish',round=2,
                     unapplied_author_requests=[author_issue()])
    before=store.get('jobs',j['id'])
    version=store.get('books',b['id'])['version']
    client=TestClient(create_app(store.root))
    result=client.post(f"/api/v2/jobs/{j['id']}/decisions",json=dict(action='retry_failed_chapters',expected_version=version))
    assert result.status_code==200
    after=store.get('jobs',j['id'])
    assert after['status']=='queued' and after['repair_queue']==[1]
    assert after['revision']==source['id'] and after['budget']==before['budget']
    assert after['round']==2 and after['snapshot']==before['snapshot']
    assert client.post(f"/api/v2/jobs/{j['id']}/decisions",json=dict(action='retry_failed_chapters',expected_version=version)).status_code==409
    store.update_job(j['id'],status='revision_incomplete',stage='finish')
    with pytest.raises(Conflict,match='补救已用完'):
        JobService(store).decide(j['id'],DecisionCommand('retry_failed_chapters',version))


def test_recovery_refuses_changed_or_adopted_candidate(setup):
    store,settings=setup
    gateway,b,j=new_job(store,settings,count=1)
    source=seed_repair(store,b,j,'我说：“旧台词。”',[author_issue()])
    store.update_job(j['id'],status='candidate_ready',stage='finish',unapplied_author_requests=[author_issue()])
    with store.tx() as db:
        book=store.get('books',b['id'],db);book['accepted']=source['id'];store.put('books',b['id'],book,db)
    with pytest.raises(Conflict,match='候选已变化或已采纳'):
        JobService(store).decide(j['id'],DecisionCommand('retry_failed_chapters',book['version']))


def test_read_only_projection_discloses_old_unapplied_requests_without_migration(setup):
    store,settings=setup
    gateway,b,j=new_job(store,settings,count=1)
    seed_repair(store,b,j,'我说：“旧台词。”',[author_issue()])
    store.update_job(j['id'],status='candidate_ready',stage='finish',unapplied_author_requests=[author_issue()])
    before=store.get('jobs',j['id'])
    projected=store.projection(b['id'])['jobs'][0]
    assert projected['revision_result']['state']=='incomplete'
    assert projected['revision_result']['retry_chapters']==[1]
    assert store.get('jobs',j['id'])==before


def test_identical_patch_is_disclosed_as_noop_without_a_semantic_call(setup):
    store,settings=setup
    tasks=[]
    def transport(profile,messages,output,json_mode,task):
        tasks.append(task)
        if task=='repair':return response(json.dumps({'patches':[{'before':'旧台词','after':'旧台词'}]}))
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=1)
    source=seed_repair(store,b,j,'我说：“旧台词。”',[author_issue()])
    with SqliteSaver.from_conn_string(str(store.folder/'test.sqlite')) as saver:
        Engine(store,gateway,saver).repair(dict(job_id=j['id']))
    current=store.get('jobs',j['id'])
    assert current['revision']==source['id'] and tasks==['repair']
    assert '内容相同' in current['failed_repairs']['1']['reason']
