"""Source-grounded departure order regression, with real stage/fake transport."""
from copy import deepcopy
import json

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, new_job, response
from test_v2_bug_audit import seed_repair
from agent_runtime.v2.departure import departure_conflicts, departure_issues
from agent_runtime.v2.revision_safety import mechanical_report
from agent_runtime.v2.quality_regression import load_cases, reference_candidate, run_offline
from agent_runtime.v2.engine import Engine
from agent_runtime.v2 import saved_repair


BOARD='同伴扶我坐进后排。'
DEPART='汽车驶离剧场。'
APPROACH='同伴又牵着我走向车门。'
CLEAN=BOARD+'\n'+DEPART
BAD=CLEAN+'\n'+APPROACH


@pytest.mark.parametrize('text',[
    BAD,
    '我已经上车。\n车子已经开走。\n我又走向车门。',
    '我已经上车驶离剧场。\n我又走向车门。',
    '同伴扶我上车，自己也坐进副驾驶。\n车子缓缓启动，驶向远方。\n后视镜里，会场渐渐远去。\n我不再回头，任由同伴推着我走向车门。',
    '我坐进出租车。\n出租车驶离路口。\n我走到那辆车的车门旁。',
    '我们上车。\n我们的车开走了。\n我们再次走向车门。',
    '我没有犹豫，坐进后排。\n汽车驶离剧场。\n我跟着同伴，再次走向车门。',
    BOARD+DEPART+APPROACH,
    BOARD+'\r\n \r\n'+DEPART+'\r\n'+APPROACH,
])
def test_clear_board_depart_approach_chain_has_current_original_evidence(text):
    chapters=[dict(number=8,text=text)]
    before=deepcopy(chapters)
    rows=departure_conflicts(chapters)
    assert len(rows)==1
    row=rows[0]
    assert row['kind']=='departure_order' and row['chapter']==8
    paragraphs=[p.strip() for p in text.splitlines() if p.strip()]
    for key in ('boarding','departure','approach'):
        ref=row[key]
        assert paragraphs[ref['paragraph']-1]==ref['quote']
        assert ref['action_quote'] in ref['quote']
    assert chapters==before


NORMALS=[
    ('memory-block','我想起上周离场的情景。\n'+BAD),
    ('memory-return','我记得那次离场。\n'+CLEAN+'\n手机震动，把我拉回今天的台阶旁。\n'+APPROACH),
    ('recall','我清楚地记得当时的情景。\n'+BAD),
    ('plan-block','我设想接下来的安排。\n'+BAD),
    ('planned-boarding','我打算坐进后排。\n'+DEPART+'\n'+APPROACH),
    ('planned-departure',BOARD+'\n汽车即将驶离剧场。\n'+APPROACH),
    ('waiting',BOARD+'\n等对方出来，汽车才会驶离剧场。\n'+APPROACH),
    ('return',CLEAN+'\n汽车掉头返回剧场。\n我们下车去取遗落的相机。\n'+APPROACH),
    ('arrival',CLEAN+'\n汽车在河堤边停下。\n我们下车拍照。\n'+APPROACH),
    ('get-out',CLEAN+'\n我们下了车。\n'+APPROACH),
    ('next-day',CLEAN+'\n第二天下午，我走向车门。'),
    ('time-gap',CLEAN+'\n半小时后，我走向车门。'),
    ('quoted','他说：“我已经上车。车子开走了。我又走向车门。”'),
    ('multiline-quoted','他念道：“\n'+BAD+'\n”'),
    ('reported','他对我说他已上车。\n'+DEPART+'\n'+APPROACH),
    ('news','新闻报道同伴扶我上车。\n'+DEPART+'\n'+APPROACH),
    ('negative-boarding','我没有上车。\n'+DEPART+'\n'+APPROACH),
    ('failed-assistance','同伴没能扶我上车。\n'+DEPART+'\n'+APPROACH),
    ('attempted','同伴试图扶我上车。\n'+DEPART+'\n'+APPROACH),
    ('request','他要求同伴扶我上车。\n'+DEPART+'\n'+APPROACH),
    ('command','同伴让我上车。\n'+DEPART+'\n'+APPROACH),
    ('not-departed',BOARD+'\n汽车并没有驶离剧场。\n'+APPROACH),
    ('only-started',BOARD+'\n汽车缓缓启动。\n'+APPROACH),
    ('other-passenger','我扶同伴上车。\n'+DEPART+'\n我又走向车门。'),
    ('other-approach',CLEAN+'\n司机走向车门。'),
    ('observed-approach',CLEAN+'\n我看着路边的人走向车门。'),
    ('other-car',CLEAN+'\n我走向另一辆轿车的车门。'),
    ('observed-car',BOARD+'\n我看着路边的汽车驶离。\n'+APPROACH),
    ('another-owner',BOARD+'\n朋友的汽车驶离剧场。\n'+APPROACH),
    ('bus','我上了公交车。\n公交车驶离站台。\n我起身走向车门，准备下车。'),
    ('inside',CLEAN+'\n我沿着车内的过道走向车门。'),
    ('loop',CLEAN+'\n时间循环重置了。\n'+APPROACH),
    ('dream', '梦里，'+BAD),
    ('boarding-question','我上车了吗？\n'+DEPART+'\n'+APPROACH),
    ('before-boarding','我坐进后排之前。\n'+DEPART+'\n'+APPROACH),
    ('uncertain','同伴似乎扶我上车。\n'+DEPART+'\n'+APPROACH),
    ('negative-short','同伴未扶我上车。\n'+DEPART+'\n'+APPROACH),
    ('negative-refusal','同伴不肯扶我上车。\n'+DEPART+'\n'+APPROACH),
    ('before-departure',BOARD+'\n汽车驶离剧场之前。\n'+APPROACH),
    ('hypothetical-boarding','同伴扶我上车的话。\n'+DEPART+'\n'+APPROACH),
    ('contrast-return',CLEAN+'\n汽车没有掉头但我们下了车。\n'+APPROACH),
    ('other-subject-after',CLEAN+'\n我站在一旁，但走向车门的不是我。'),
    ('driven-back',CLEAN+'\n汽车开回剧场，停在原地。\n'+APPROACH),
    ('parked',CLEAN+'\n我们停好车。\n'+APPROACH),
    ('car-stopped',CLEAN+'\n汽车已经停稳。\n'+APPROACH),
    ('contrast-stop',CLEAN+'\n汽车没有掉头却停了车。\n'+APPROACH),
    ('past-frame','三年前，'+BAD),
]


@pytest.mark.parametrize('name,text',NORMALS,ids=[x[0] for x in NORMALS])
def test_memories_plans_returns_and_other_actors_are_not_reported(name,text):
    assert departure_conflicts([dict(number=1,text=text)])==[]
    assert mechanical_report('',text)['passed']


def test_explicit_negative_return_does_not_fake_a_real_transition():
    text=CLEAN+'\n我并没有下车。\n汽车没有掉头返回剧场。\n'+APPROACH
    assert len(departure_conflicts([dict(number=1,text=text)]))==1


def test_adjacent_chapters_can_share_state_but_gap_or_return_cannot():
    assert departure_conflicts([dict(number=8,text=CLEAN),dict(number=9,text=APPROACH)])[0]['paragraph']==1
    assert not departure_conflicts([dict(number=8,text=CLEAN),dict(number=10,text=APPROACH)])
    assert not departure_conflicts([dict(number=8,text=CLEAN),dict(number=9,text='第二天我们返回现场。\n'+APPROACH)])
    assert not mechanical_report('',APPROACH,CLEAN)['passed']


def test_state_is_bounded_instead_of_linking_remote_scenes():
    text=CLEAN+'\n'+'\n'.join('我核对第'+str(i)+'份文件。' for i in range(30))+'\n'+APPROACH
    assert not departure_conflicts([dict(number=1,text=text)])


def test_shared_guard_blocks_new_conflict_and_allows_repair_or_unrelated_edit():
    assert not mechanical_report(CLEAN,BAD)['passed']
    assert mechanical_report(BAD,CLEAN)['passed']
    assert mechanical_report(BAD,BAD+'\n夜色渐深。')['passed']
    assert mechanical_report(BAD,'\n\n'+BAD)['passed']
    assert saved_repair.mechanical_report is mechanical_report
    assert not saved_repair.mechanical_report(CLEAN,BAD)['passed']
    # A previous chapter's identical existing error cannot exempt a new one.
    assert not mechanical_report('',BAD,BAD)['passed']


def test_machine_issue_is_bound_to_source_and_does_not_edit_any_text():
    revision=dict(id='version',chapters=[dict(number=1,text=BAD)])
    original=deepcopy(revision)
    row=departure_issues(revision)[0]
    assert row['origin']=='machine' and row['status']=='confirmed' and row['check']=='departure_order'
    assert row['quote']==APPROACH and len(row['related_evidence'])==2
    assert revision==original


def test_current_regression_cases_have_no_departure_false_positives_or_known_guard_miss():
    cases=load_cases()
    for case in cases:
        rows=departure_conflicts(case['input']['chapters'])
        if case['judge_only']['disposition']=='normal':assert rows==[],case['id']
        if case['kind']=='event_order' and case['judge_only']['disposition']=='defect':assert rows,case['id']
    report=run_offline(cases)
    assert report['current_mechanical_rule_gaps']==[]
    assert report['real_model_quality']['status']=='not_measured'


def test_real_repair_vetoes_new_departure_error_before_buying_semantic_check(setup):
    store,settings=setup
    old='我在车窗上看见自己的影子。'
    text=CLEAN+'\n'+old
    calls=[]
    def transport(profile,messages,output,json_mode,task):
        calls.append(task)
        assert task=='repair'
        return response(json.dumps(dict(patches=[dict(before=old,after=APPROACH)])))
    gateway,book,job=new_job(store,settings,transport,count=1)
    issue=dict(id='edit',chapter=1,paragraph=3,quote=old,category='作者要求',origin='author',status='confirmed',reason='调整末句动作')
    baseline=seed_repair(store,book,job,text,[issue])
    with SqliteSaver.from_conn_string(':memory:') as saver:Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    current=store.get('jobs',job['id'])
    assert calls==['repair'] and current['revision']==baseline['id']
    assert '已驶离' in current['failed_repairs']['1']['reason']
    assert store.get('revisions',current['revision'])['chapters'][0]['text']==text


def test_real_review_finds_conflict_even_when_model_returns_no_issue(setup):
    store,settings=setup
    calls=[]
    def transport(profile,messages,output,json_mode,task):
        calls.append(task)
        if task=='review':return response('{"issues":[]}')
        assert task=='pov_review'
        return response(json.dumps(dict(issues=[],chapter_checks=[dict(chapter=1,pov='pass',quote_paragraph=1,
            segments=[dict(start=1,end=3,source='direct',source_key='1:direct:1',quote_paragraph=1)])])))
    gateway,book,job=new_job(store,settings,transport,count=1)
    text='我坐进后排。\n'+DEPART+'\n'+APPROACH
    baseline=seed_repair(store,book,job,text,[])
    store.update_job(job['id'],kind='review',stage='review')
    with SqliteSaver.from_conn_string(':memory:') as saver:Engine(store,gateway,saver).review(dict(job_id=job['id']))
    current=store.get('jobs',job['id'])
    rules=[i for i in current['issues'] if i.get('check')=='departure_order']
    assert len(rules)==1 and rules[0]['status']=='confirmed'
    assert current['revision']==baseline['id'] and store.get('books',book['id'])['accepted'] is None
    assert set(calls)<={'review','pov_review'}
