import json

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, new_job, response, fake
from test_v2_bug_audit import seed_repair
from agent_runtime.v2.api import create_app
from agent_runtime.v2.control import chars, length_report, writing_units, event_replays, pov_leads, rolling_length_budget
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.quality import coverage_report, verification_report
from agent_runtime.v2.store import digest, Conflict
from agent_runtime.v2.story import memory, scenes


def fixture_book(count=3, target=300):
    return dict(brief=dict(chapter_count=count,target_chars=target,pov='第一人称',narrator_name='林晚',
                           chapter_min_chars=50,chapter_max_chars=200),
                plan=dict(narrator_name='林晚',characters=[dict(name='林晚'),dict(name='陈平')],
                          chapters=[dict(number=i+1,target_chars=target//count,goal='推进') for i in range(count)]))


def manuscript(*texts):
    return dict(id='revision',facts=[],chapters=[dict(number=i+1,text=t,complete=True) for i,t in enumerate(texts)])


def test_global_overrun_detected_when_every_chapter_is_below_old_threshold():
    report=length_report(manuscript(*(['字'*140]*3)),fixture_book())
    assert report['status']=='over'
    assert report['actual_chars']==420
    assert sum(c['target_chars'] for c in report['chapters'])==300
    assert all(c['target_chars']>=c['minimum_chars'] for c in report['chapters'])


def test_incomplete_story_does_not_expand_existing_chapter_to_whole_target():
    report=length_report(manuscript('字'*100),fixture_book())
    assert report['status']=='in_progress'
    assert report['chapters']==[]


def test_total_only_contract_repairs_underlength_without_imposing_chapter_ranges():
    book=fixture_book()
    book['brief'].update(chapter_count=2,chapter_min_chars=None,chapter_max_chars=None,max_total_chars=18000,target_chars=12000)
    report=length_report(manuscript('字'*2300,'字'*900),book)
    assert report['status']=='under' and len(report['chapters'])==2
    assert sum(c['target_chars'] for c in report['chapters'])==report['lower']
    within=length_report(manuscript('字'*10000,'字'*3000),book)
    assert within['status']=='within_range' and within['chapters']==[]


def test_scoped_compression_respects_unedited_chapters_and_reports_infeasibility():
    rev=manuscript('字'*140,'字'*140,'字'*140)
    report=length_report(rev,fixture_book(),[1])
    assert not report['scope_feasible']
    assert report['chapters']==[]


def test_length_tolerance_and_actual_unicode_count():
    book=fixture_book(1,100)
    book['brief']['length_tolerance']=.2
    assert length_report(manuscript('字'*115),book)['status']=='within_range'
    assert chars('甲 \n😀。')==3


def test_scene_units_preserve_order_and_exact_allocation():
    c=dict(number=1,goal='新信息',target_chars=1500,
           scene_tasks=[dict(event='读信',weight=2),dict(event='回信',weight=1)])
    units=writing_units(c,dict(scene_chars=400),8192)
    assert sum(u['target_chars'] for u in units)==1500
    assert max(u['target_chars'] for u in units)<=400
    assert [u['scene']['event'] for u in units]==['读信']*3+['回信']*2
    with pytest.raises(Conflict,match='静默跳过'):
        writing_units(dict(number=1,goal='推进',target_chars=1,scenes=['读信','回信']),{},8192)


def test_scene_compiler_derives_ordered_beats_without_inventing_plot():
    compiled=scenes(dict(number=1,goal='推进',target_chars=900,scene_tasks=[dict(
        event='打开抽屉', before='抽屉关闭', after='发现账本',
        new_information='账本指向姐姐去向',
        beats=[dict(action='打开抽屉',change='看见账本',consequence='获得线索',weight=2),
               dict(action='确认线索',change='决定追查',consequence='承担风险',weight=1)]
    )]))
    assert len(compiled)==1 and len(compiled[0]['beats'])==2
    assert sum(b['target_chars'] for b in compiled[0]['beats'])==compiled[0]['target_chars']==900
    assert [b['action'] for b in compiled[0]['beats']]==['打开抽屉','确认线索']


def test_rolling_length_budget_reserves_future_and_reports_pressure():
    book=dict(brief=dict(max_total_chars=2000,target_chars=1800),
              plan=dict(chapters=[dict(number=1,target_chars=1000),dict(number=2,target_chars=1000)]))
    revision=dict(chapters=[dict(number=1,text='字'*900)])
    ledger=rolling_length_budget(revision,book,2,'',1000,[1000])
    assert ledger['committed_chars']==900
    assert ledger['future_floor_chars']==700
    assert ledger['reserve_chars']==200
    assert ledger['generation_target_chars']==200
    assert ledger['pressure']


def test_existing_brief_without_scene_setting_uses_one_normal_short_story_unit():
    units=writing_units(dict(number=1,goal='推进',target_chars=1300,scenes=['推进']),{},8192)
    assert len(units)==1


def test_strict_chapter_range_uses_beat_level_units():
    units=writing_units(dict(number=1,goal='推进',target_chars=1000,scenes=['推进']),
                        dict(scene_chars=1600,chapter_min_chars=800,chapter_max_chars=1100),8192)
    assert len(units)==1 and sum(u['target_chars'] for u in units)==1000
    assert units[-1]['chapter_end'] and 'strict_min_chars' not in units[-1]


def test_short_story_ceiling_prevents_artificial_scene_split():
    units=writing_units(dict(number=1,goal='推进',target_chars=1200,scene_tasks=[dict(event='推进')]),
                        dict(scene_chars=1196,chapter_min_chars=1000,chapter_max_chars=1200),8192)
    assert len(units)==1 and units[0]['chapter_end']


def event(chapter,text,**changes):
    return dict(kind='event',event_mode='occurrence',chapter=chapter,paragraph=1,quote=text,
                subject='林晚',action='支付',object='维修费两千元',time='第二天',before='未支付',after='已支付',
                source_hash=digest(text),status='pending',**changes)


def test_event_replay_uses_semantics_fields_with_both_actual_quotes():
    rev=manuscript('我付了两千元的修理费。','我把二十张百元纸币交给修理师傅。')
    rev['facts']=[event(c['number'],c['text']) for c in rev['chapters']]
    result=event_replays(rev)
    assert len(result)==1 and result[0]['origin']=='event_memory'
    assert result[0]['status']=='pending'
    assert result[0]['related_evidence'][0]['quote']==rev['chapters'][0]['text']


@pytest.mark.parametrize('change',[dict(event_mode='recall'),dict(event_mode='claim'),dict(time='第三天'),dict(after='支付第二笔款'),dict(quote='捏造引文')])
def test_recall_claim_new_time_new_outcome_or_fake_quote_not_replay(change):
    rev=manuscript('我付了两千元。','我又交了维修费。')
    first=event(1,rev['chapters'][0]['text'])
    second=event(2,rev['chapters'][1]['text']);second.update(change)
    rev['facts']=[first,second]
    assert event_replays(rev)==[]


def test_character_claim_never_enters_occurred_events():
    rev=manuscript('他说我付了两千元。')
    f=event(1,rev['chapters'][0]['text']);f['event_mode']='claim';rev['facts']=[f]
    assert memory(rev,fixture_book(1)['plan'])['event']==[]
    assert memory(rev,fixture_book(1)['plan'])['character_speech']==[f]


@pytest.mark.parametrize('text',['他说：“他心里想离开。”','后来陈平告诉我，他心里想离开。','我猜他心里想离开。','我再次回到店里，陈平递来一杯水。'])
def test_valid_dialogue_reports_inference_and_revisit_not_pov_leads(text):
    assert pov_leads(manuscript(text),fixture_book(1))==[]


def test_explicit_undisclosed_thought_is_a_source_lead_with_correct_excerpt():
    text='前面的铺垫。'*40+'陈平心里想，姐姐嫌弃自己。这些念头他没有告诉我。'
    result=pov_leads(manuscript(text),fixture_book(1))
    assert len(result)==1
    assert '陈平心里想' in result[0]['quote']
    assert result[0]['quote'] in text


def test_remote_scene_lead_covers_remaining_actions_not_only_one_bad_sentence():
    text='陈平放下手机。\n“我不会走。”\n他拍了一下桌子。\n与此同时，城市另一端的咖啡馆里。\n我坐在窗边。'
    result=pov_leads(manuscript(text),fixture_book(1))
    assert len(result)==1 and result[0]['status']=='pending'
    assert result[0]['paragraph']==1 and result[0]['paragraph_end']==3
    assert result[0]['quote']=='陈平放下手机。\n“我不会走。”\n他拍了一下桌子。'


@pytest.mark.parametrize('source', ['我站在门口。', '后来他告诉我这些事。', '我记得那时的场景。'])
def test_remote_scene_lead_does_not_override_existing_presence_report_or_memory(source):
    text=source+'\n陈平放下手机。\n他拍了一下桌子。\n与此同时，城市另一端的咖啡馆里。\n我坐在窗边。'
    assert pov_leads(manuscript(text),fixture_book(1))==[]


def test_pov_pass_cannot_borrow_future_paragraph_to_explain_earlier_scene():
    rev=manuscript('她在病床上闭上眼。\n我在电话里听说她病重。')
    row=dict(chapter=1,pov='pass',quote=rev['chapters'][1-1]['text'].splitlines()[1],segments=[
        dict(start=1,end=1,source='reported',quote='她在病床上闭上眼。',source_quote='我在电话里听说她病重。'),
        dict(start=2,end=2,source='reported',quote='我在电话里听说她病重。')])
    assert coverage_report(rev,dict(chapter_checks=[row]),[],True)[0]['pov']=='unchecked'


def write_transport(profile,messages,output,json_mode,task):
    if task!='write':return fake(profile,messages,output,json_mode,task)
    p=json.loads(messages[-1]['content']);unit=p['当前场景'];index=p['本章分段']['number']
    prefix=f'我把第{index}张纸收好。'
    return response(prefix+'风'*(unit['target_chars']-len(prefix)-1)+'。\nSCENE_END')


def seed_write(store,settings,transport=write_transport):
    gateway,b,j=new_job(store,settings,transport,count=1)
    with store.tx() as db:
        b=store.get('books',b['id'],db)
        b['brief'].update(target_chars=200,scene_chars=100)
        from test_v2_runtime import supported_result
        b['plan']=dict(causal_checks=supported_result(),chapters=[dict(number=1,goal='逐步读信',target_chars=200,scenes=['读第一页','读第二页'])])
        store.put('books',b['id'],b,db)
    store.update_job(j['id'],stage='write')
    return gateway,b,j


def test_scene_boundary_pause_and_restart_do_not_repeat_saved_scene(setup):
    store,settings=setup
    gateway,b,j=seed_write(store,settings)
    with SqliteSaver.from_conn_string(str(store.folder/'units.sqlite')) as saver:
        Engine(store,gateway,saver).write(dict(job_id=j['id']))
    current=store.get('jobs',j['id'])
    assert current['writing_state']['next_unit']==1
    assert current['revision'] is None
    store.control(j['id'],'pause');store.control(j['id'],'resume')
    with SqliteSaver.from_conn_string(str(store.folder/'units.sqlite')) as saver:
        Engine(store,gateway,saver).write(dict(job_id=j['id']))
    result=store.projection(b['id'])['candidate']
    assert len(result['chapters'])==1
    assert chars(result['chapters'][0]['text'])==200
    assert len(result['chapters'][0]['scene_spans'])==2
    assert len(result['chapters'][0]['scene_records'])==2
    assert all(r['status']=='committed' and r['text_hash'] for r in result['chapters'][0]['scene_records'])
    assert store.get('jobs',j['id'])['budget']['calls']==2


def test_scene_response_saved_before_crash_replays_without_charge(setup):
    store,settings=setup
    gateway,b,j=seed_write(store,settings)
    commit=store.node_commit
    store.node_commit=lambda *a: (_ for _ in ()).throw(RuntimeError('exit before unit commit'))
    with SqliteSaver.from_conn_string(str(store.folder/'units.sqlite')) as saver:
        with pytest.raises(RuntimeError):Engine(store,gateway,saver).write(dict(job_id=j['id']))
    store.node_commit=commit
    with SqliteSaver.from_conn_string(str(store.folder/'units.sqlite')) as saver:
        Engine(store,gateway,saver).write(dict(job_id=j['id']))
    assert store.get('jobs',j['id'])['budget']['calls']==1
    assert store.get('jobs',j['id'])['writing_state']['next_unit']==1


def test_replan_archives_partial_scenes_instead_of_losing_them(setup):
    store,settings=setup
    gateway,b,j=seed_write(store,settings)
    with SqliteSaver.from_conn_string(str(store.folder/'units.sqlite')) as saver:
        Engine(store,gateway,saver).write(dict(job_id=j['id']))
    store.update_job(j['id'],status='paused')
    client=TestClient(create_app(store.root))
    assert client.post(f"/api/v2/jobs/{j['id']}/decisions",json=dict(action='replan',expected_version=b['version'],brief=dict(b['brief'],chapter_count=2))).status_code==200
    changed=store.get('jobs',j['id'])
    assert changed['writing_state'] is None
    assert chars(changed['fragment_history'][0]['text'])==100


def test_word_count_can_override_models_false_resolved_claim():
    target=dict(id='length',chapter=1,category='篇幅',before_hash=digest('字'*150),repair_target_chars=100)
    rev=manuscript('字'*140)
    row=dict(issue_id='length',status='resolved',quote='字'*140,preserved=True,no_regression=True)
    assert verification_report(rev,[target],dict(verifications=[row]))[0]['status']=='unresolved'


def test_non_improving_compression_is_retained_as_unapplied_candidate(setup):
    store,settings=setup
    text='我读完信，决定离开。'+'风'*180+'。'
    gateway,b,j=new_job(store,settings,lambda *a:response(text+'我又读了一遍。'),count=1)
    issue=dict(id='length',chapter=1,category='篇幅',status='confirmed',repair_target_chars=100)
    revision=seed_repair(store,b,j,text,[issue])
    with SqliteSaver.from_conn_string(str(store.folder/'reject.sqlite')) as saver:
        Engine(store,gateway,saver).repair(dict(job_id=j['id']))
    assert store.get('books',b['id'])['candidate']==revision['id']
    current=store.get('jobs',j['id'])
    assert '没有改善' in current['warnings'][-1]
    assert current['repair_partial']['text']==text+'我又读了一遍。'


def test_length_repair_plans_removable_span_before_writer_patch(setup):
    store,settings=setup
    phrase='窗外的风从破旧的窗缝里吹进来，带着潮湿的气味，吹动桌上的纸张，也让屋里的灯光不停摇晃。'
    removable=phrase*20
    shortened=phrase*12
    text='我走进屋，拿起账本。'+removable
    calls=[]
    def transport(profile,messages,output,json_mode,task):
        calls.append(task)
        if task=='compression_plan':
            return response(json.dumps({'segments':[{'quote':removable,'action':'delete','reason':'重复环境描写','preserve':'账本线索'}],
                                        'protected_events':['拿起账本'],'summary':'先删除重复环境'}))
        if task=='repair':
                return response(json.dumps({'patches':[{'before':removable,'after':shortened}], 'protected_change':False}))
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=1)
    issue=dict(id='length',chapter=1,category='篇幅',status='confirmed',repair_target_chars=650)
    seed_repair(store,b,j,text,[issue])
    with SqliteSaver.from_conn_string(str(store.folder/'plan.sqlite')) as saver:
        Engine(store,gateway,saver).repair(dict(job_id=j['id']))
    assert calls[:2]==['compression_plan','repair']
    result=store.projection(b['id'])['candidate']['chapters'][0]['text']
    assert removable not in result and shortened in result and '拿起账本' in result


def test_repair_verifier_format_failure_keeps_valid_patch_as_uncertain(setup):
    store,settings=setup
    old='他心里暗自决定离开。'+'雨声压过了街上的脚步。'*30
    new='他对我说，他决定离开。'+'雨声压过了街上的脚步。'*30
    def transport(profile,messages,output,json_mode,task):
        if task=='repair':return response(json.dumps({'patches':[{'before':old,'after':new}]}))
        if task=='repair_check':return response('{"issue_checks":'+' '*3000,'format_loop')
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=1)
    issue=dict(id='pov',chapter=1,category='视角',status='confirmed',quote=old)
    seed_repair(store,b,j,old,[issue])
    with SqliteSaver.from_conn_string(str(store.folder/'optional-check.sqlite')) as saver:
        Engine(store,gateway,saver).repair(dict(job_id=j['id']))
    current=store.get('jobs',j['id']);candidate=store.get('revisions',current['revision'])
    assert candidate['chapters'][0]['text']==new
    assert any('复核暂不可用' in w for w in current.get('warnings',[]))


def test_pov_review_is_per_chapter_and_late_chapter_never_silently_skipped(setup):
    store,settings=setup
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content'])
        if task=='pov_review':
            n=p['正文'][0]['chapter'];seen.extend(c['chapter'] for c in p['正文'])
            assert 1<=len(p['正文'])<=3
            assert p['JSON_CONTRACT']['chapter_checks'][0]['chapter']==n
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=3)
    with store.tx() as db:
        b=store.get('books',b['id'],db);b['plan']=fixture_book()['plan']
        rev=store.revision(db,b,manuscript('我在门口等。'+'风'*93+'。','陈平心里想，林晚不会原谅他。','我在门口等。'+'风'*93+'。')['chapters'],complete=True)
    store.update_job(j['id'],stage='review',revision=rev['id'])
    with SqliteSaver.from_conn_string(str(store.folder/'pov.sqlite')) as saver:
        Engine(store,gateway,saver).review(dict(job_id=j['id']))
    # The main response supplies no coverage, so all missing chapters must
    # be checked, including the otherwise quiet last chapter.
    assert seen==[1,2,3]


def test_length_candidate_hard_gate_rejects_large_scene_overrun():
    from agent_runtime.v2.control import candidate_score
    unit=dict(target_chars=1000)
    book=fixture_book(1,1000)
    assert candidate_score('字'*1901,True,unit,book)[3]==1
    assert candidate_score('字'*1150,True,unit,book)[3]==0
    assert candidate_score('字'*200,True,unit,book)[4]==1


def test_explicit_chapter_range_is_a_hard_generation_gate():
    from agent_runtime.v2.control import candidate_score
    unit=dict(target_chars=1000,chapter_end=True)
    book=fixture_book(1,1000)
    book['brief'].update(chapter_min_chars=800,chapter_max_chars=1100)
    assert candidate_score('字'*1000,True,unit,book)[6]==0
    assert candidate_score('字'*1200,True,unit,book)[6]==1
    assert candidate_score('字'*700,True,unit,book)[6]==1


def test_unique_patch_match_ignores_only_whitespace_and_quote_format():
    from agent_runtime.v2.quality import locate_before
    source='第二天我等他。他捏着存折。\n我说：“明天再来。”'
    before='第二天我等他。\n他捏着存折。\n我说:"明天再来。"'
    assert locate_before(source,before)==source
    assert locate_before(source+'\n'+source,before) is None
    assert locate_before(source,before.replace('存折','账本')) is None


def test_new_guess_cannot_mask_undisclosed_thought_in_automatic_repair(setup):
    store,settings=setup
    old='陈平心里想，姐姐嫌弃他没出息。'
    new='我猜他在想，姐姐嫌弃他没出息。'
    gateway,b,j=new_job(store,settings,lambda *a:response(json.dumps(dict(patches=[dict(before=old,after=new)]))),count=1)
    rev=seed_repair(store,b,j,old,[dict(id='pov',chapter=1,category='视角',status='confirmed',quote=old)])
    with SqliteSaver.from_conn_string(str(store.folder/'guess.sqlite')) as saver:
        Engine(store,gateway,saver).repair(dict(job_id=j['id']))
    assert store.get('books',b['id'])['candidate']==rev['id']
    assert '新增猜测' in store.get('jobs',j['id'])['warnings'][-1]


def test_negative_disclosure_is_not_a_reported_source():
    text='陈平心里想，姐姐嫌弃他。这些念头他从没有告诉林晚。'
    row=dict(chapter=1,pov='pass',quote=text,segments=[dict(start=1,end=1,source='reported',quote=text,source_quote='这些念头他从没有告诉林晚。')])
    assert coverage_report(manuscript(text),dict(chapter_checks=[row]),[],True)[0]['pov']=='unchecked'


def test_provider_json_loop_uses_one_plain_format_repair(setup):
    store,settings=setup
    modes=[]
    def transport(profile,messages,output,json_mode,task):
        modes.append(json_mode)
        return response('{"issues":'+' '*3000,'format_loop') if json_mode else response('{"issues":[]}')
    gateway,b,j=new_job(store,settings,transport)
    assert gateway.structured(j['id'],'json-loop','review',{'JSON_CONTRACT':{'issues':[]}})=={'issues':[]}
    assert modes==[True,False]
    assert store.get('jobs',j['id'])['budget']['calls']==2


def test_actual_length_end_reason_is_not_accepted_even_when_json_closes(setup):
    store,settings=setup
    count=[]
    def transport(*args):
        count.append(1)
        return response('{"facts":[]}', 'length' if len(count)==1 else 'stop')
    gateway,b,j=new_job(store,settings,transport)
    assert gateway.structured(j['id'],'length-json','extract',{'JSON_CONTRACT':{'facts':[]}})=={'facts':[]}
    assert len(count)==2


def test_model_category_alias_cannot_hide_evidence_bound_contradiction(setup):
    store,settings=setup
    first,second='我付了两千元。','我付了三千元。'
    def transport(profile,messages,output,json_mode,task):
        if task=='review':return response(json.dumps(dict(issues=[dict(chapter=2,paragraph=1,quote=second,category='因果/事实',defect_type='contradiction',certainty='clear',protected=False,reason='同一笔支出金额不一致',related_evidence=[dict(chapter=1,paragraph=1,quote=first)])])))
        return fake(profile,messages,output,json_mode,task)
    gateway,b,j=new_job(store,settings,transport,count=2)
    with store.tx() as db:
        b=store.get('books',b['id'],db);b['plan']=fixture_book(2,200)['plan']
        rev=store.revision(db,b,manuscript(first,second)['chapters'],complete=True)
    store.update_job(j['id'],stage='review',revision=rev['id'])
    with SqliteSaver.from_conn_string(str(store.folder/'category.sqlite')) as saver:
        Engine(store,gateway,saver).review(dict(job_id=j['id']))
    issue=next(i for i in store.get('jobs',j['id'])['issues'] if i.get('reported_category')=='因果/事实')
    assert issue['category']=='因果' and issue['status']=='confirmed'


def test_json_quote_repair_preserves_literal_text_without_completing_truncation():
    from agent_runtime.v2.gateway import parse_json
    data,repaired=parse_json('{"suggestion":"调整为“剩下的……\"，以符合逻辑。","issues":[]}')
    assert repaired and data['suggestion']=='调整为“剩下的……"，以符合逻辑。'
    with pytest.raises(json.JSONDecodeError):parse_json('{"suggestion":"还没结束')
    assert parse_json('{"issues":[]}')==({'issues':[]},False)


def test_narrator_name_shift_is_a_lead_but_quoted_name_is_not():
    book=fixture_book(1)
    assert pov_leads(manuscript('林晚站在门外，等陈平回来。'),book)
    assert not pov_leads(manuscript('他说：“林晚站在门外。”我点点头。'),book)


def test_different_transactions_and_character_claims_block_auto_judgment():
    from agent_runtime.v2.control import conflicting_event_evidence
    rev=manuscript('我买了股票。','我买了房子。')
    a=event(1,rev['chapters'][0]['text']);a['object']='股票'
    b=event(2,rev['chapters'][1]['text']);b['object']='房子'
    rev['facts']=[a,b]
    issue=dict(category='重复',chapter=2,quote=b['quote'],related_evidence=[dict(chapter=1,quote=a['quote'])])
    assert conflicting_event_evidence(issue,rev)
    issue['category']='因果'
    for f in rev['facts']:f['event_mode']='claim'
    assert conflicting_event_evidence(issue,rev)


def test_editor_budget_override_and_combined_context_are_validated(setup):
    from agent_runtime.v2.gateway import reasoning_allowance
    store,settings=setup
    client=TestClient(create_app(store.root))
    profiles=client.get('/api/v2/model-profiles').json()
    profiles['editor']['pov_thinking_budget']=1024
    assert reasoning_allowance(profiles['editor'],'pov_review')==1024
    profiles['editor'].update(context_window=8192,max_output=7500)
    assert client.put('/api/v2/model-profiles',json=profiles).status_code==422


def test_replan_extreme_remaining_weights_still_keep_all_targets_positive():
    from agent_runtime.v2.engine import normalize_plan
    locked=[dict(number=1,goal='已写',target_chars=1000)]
    plan=normalize_plan(dict(chapters=[dict(goal='已写',target_chars=1),dict(goal='主事件',target_chars=1000000)]+[dict(goal='承接',target_chars=1) for _ in range(10)]),dict(chapter_count=12,target_chars=12000),locked)
    assert min(c['target_chars'] for c in plan['chapters'])>=1
    assert sum(c['target_chars'] for c in plan['chapters'])==12000


def test_author_confirmation_overrides_extracted_claim_classification():
    rev=manuscript('他声称我付了两千元。')
    f=event(1,rev['chapters'][0]['text']);f.update(event_mode='claim',status='author_confirmed');rev['facts']=[f]
    assert memory(rev,fixture_book(1)['plan'])['event']==[f]


def test_real_provider_slots_serialize_and_paused_waiter_is_not_charged(setup,monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from agent_runtime.v2.gateway import Gateway
    store,settings=setup
    gateway,b,j=new_job(store,settings)
    other=store.create_book('第二本',b['brief'])
    second=store.create_job(other['id'],0,'write','',j['request']['budget'],'second-provider-job',j['snapshot'])
    first_gateway=Gateway(store,settings);second_gateway=Gateway(store,settings)
    monkeypatch.setenv('OPENAI_COMPATIBLE_API_KEY','test-only-not-transmitted')
    started=threading.Event();release=threading.Event()
    def request(*args):
        started.set()
        assert release.wait(3)
        return response('{"facts":[]}')
    first_gateway.request=request
    second_gateway.request=lambda *a:pytest.fail('paused waiter reached provider')
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(first_gateway.call,j['id'],'first','extract',{'JSON_CONTRACT':{'facts':[]}})
        assert started.wait(2)
        waiting=pool.submit(second_gateway.call,second['id'],'second','extract',{'JSON_CONTRACT':{'facts':[]}})
        store.control(second['id'],'pause')
        with pytest.raises(Conflict,match='未新增'):waiting.result(timeout=3)
        release.set();assert first.result(timeout=3)['text']=='{"facts":[]}'
    assert store.get('jobs',second['id'])['budget']['calls']==0
    assert store.get('jobs',j['id'])['budget']['calls']==1
