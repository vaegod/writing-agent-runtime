import json

from langgraph.checkpoint.sqlite import SqliteSaver

from test_v2_runtime import setup, new_job, response
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.quality import repeated_passages, coverage_report, verification_report, automatic_issue, locate_before, shortened_names
from agent_runtime.v2.store import digest


def manuscript(*texts):
    return dict(id='revision', chapters=[dict(number=i+1, text=t) for i,t in enumerate(texts)])


PARAGRAPH = '我收好桌上的账本，向门外走去。这一次我终于明白，真正需要改变的不是别人的态度，而是我自己面对生活的选择。'


def test_patch_quote_format_is_normalized_only_when_unique():
    source='他低声说：“我知道了。”'
    assert locate_before(source,'他低声说:"我知道了。"')==source
    assert locate_before(source+'\n'+source,'他低声说:"我知道了。"') is None
    assert locate_before(source,'他低声说:"我不知道。"') is None


def test_name_restoration_never_changes_authorized_alias_or_other_person():
    book=dict(plan=dict(characters=[dict(name='赵国强')]),brief={})
    issue=dict(category='称谓',status='confirmed',quote='赵强打来了电话。',suggestion='将“赵强”改为“赵国强”',related_evidence=[dict(quote='丈夫赵国强走了。')])
    assert shortened_names([issue],book)=={'赵强':'赵国强'}
    assert shortened_names([issue],book,'本次允许昵称赵强')=={}
    issue.update(quote='王婶打来了电话。',suggestion='将“王婶”改为“王桂兰”',related_evidence=[dict(quote='王桂兰走了。')])
    book['plan']['characters'].append(dict(name='王桂兰'))
    assert shortened_names([issue],book)=={}


def test_preferences_and_unsupported_inferences_never_auto_repair():
    assert not automatic_issue(dict(category='节奏',certainty='clear'))
    assert not automatic_issue(dict(category='逻辑',certainty='clear'))
    assert not automatic_issue(dict(category='因果',defect_type='contradiction',related_evidence=[]))
    assert not automatic_issue(dict(category='视角',defect_type='preference'))
    assert not automatic_issue(dict(category='视角',defect_type='pov_leak'))
    assert automatic_issue(dict(category='视角',defect_type='pov_leak',quote='他心里暗自决定离开。'))
    assert not automatic_issue(dict(category='视角',defect_type='pov_leak',quote='我在法庭听到判决。',reason='第一人称无法预知法院判决'))
    assert not automatic_issue(dict(category='因果',defect_type='contradiction',quote='他答应了，却又去劝母亲。',reason='逃避而非解决问题，削弱主角推动力',related_evidence=[dict(quote='先让你妈停止指责。')]))
    assert not automatic_issue(dict(category='重复',defect_type='replayed_event',quote='我想起他说过的那句话。',related_evidence=[{}]))
    assert not automatic_issue(dict(category='重复',defect_type='replayed_event',reason='作为结尾略显平淡',related_evidence=[{}]))
    assert not automatic_issue(dict(category='视角',defect_type='pov_leak',quote='我担心他再也不来了。'))
    assert not automatic_issue(dict(category='视角',defect_type='pov_leak',quote='张医生把笔放下，看向床上的周瑶。',
        reason='第一人称无法看见身后医生动作',related_evidence=[dict(quote='我站在病房门旁，听着他说话。')]))
    assert not automatic_issue(dict(category='视角',defect_type='pov_leak',quote='而我心里暗自决定离开。'))
    assert not automatic_issue(dict(category='视角',defect_type='pov_leak',quote='他告诉我，他心里暗自决定离开。'))
    assert automatic_issue(dict(category='视角',defect_type='pov_leak',quote='病房里，他拿走她的手机。',
        related_evidence=[dict(quote='我当天拒绝去医院，也没有收到任何转述。')]))


def test_structured_loop_stops_repeated_long_reasoning():
    from agent_runtime.v2.gateway import structured_loop
    assert structured_loop('一个无休止重复的判断过程。'*300)
    assert not structured_loop('重复'*20)


def test_review_verification_context_keeps_every_target_without_repeated_global_request():
    from copy import deepcopy
    from agent_runtime.v2.stages.review import verification_context
    instruction = '修正各章的重复和人物状态。' * 100
    targets = [dict(id=f'author-{n}', chapter=n, paragraph=1, quote='我走进门。',
                    category='作者要求', reason=instruction, suggestion=instruction,
                    before_hash='old-hash', revision='old-revision', status='confirmed')
               for n in range(1, 11)]
    targets.append(dict(id='conflict', chapter=7, paragraph=2, quote='她推了我。',
                        category='因果', reason='同一事件的说法相互冲突。', suggestion='核对事件。',
                        related_evidence=[dict(chapter=1,paragraph=3,quote='我自己摔倒了。')], protected=True))
    saved = deepcopy(targets)
    compact = verification_context(targets, instruction)
    assert targets == saved
    assert [r['id'] for r in compact] == [r['id'] for r in targets]
    assert compact[-1] == targets[-1]
    assert all(r['quote'] == t['quote'] for r,t in zip(compact,targets))
    assert len(json.dumps(compact,ensure_ascii=False)) < len(json.dumps(targets,ensure_ascii=False)) / 3
    assert all('before_hash' not in r and 'status' not in r for r in compact)


def test_json_recovery_does_not_feed_back_a_long_invalid_review_as_evidence(setup):
    store,settings=setup
    seen=[]
    def transport(profile,messages,output,json_mode,task):
        seen.append(json.loads(messages[-1]['content']))
        return response('{"issues":' + '旧记录反复输出' * 1000, 'format_loop') if len(seen)==1 else response('{"issues":[]}')
    gateway,book,job=new_job(store,settings,transport)
    assert gateway.structured(job['id'],'compact-retry','review',{'JSON_CONTRACT':{'issues':[]}})=={'issues':[]}
    assert len(seen[1]['上次响应片段']) <= 1000
    assert '不得照抄或续写' in seen[1]['格式修复']
    assert store.get('jobs',job['id'])['budget']['calls'] == 2


def test_cross_chapter_exact_and_near_repeat_are_leads():
    revision = manuscript(PARAGRAPH, PARAGRAPH.replace('桌上', '柜上'), PARAGRAPH)
    found = repeated_passages(revision)
    assert len(found) == 2
    assert {i['match'] for i in found} == {'exact', 'near'}
    assert all(i['status'] == 'pending' for i in found)
    assert found[0]['related_evidence'][0]['chapter'] == 1
    assert found[0]['chapter'] == 2


def test_return_to_place_and_pronouns_are_not_rule_violations():
    revision = manuscript('我回到老屋，他递来一杯水。', '我再次回到老屋，这次带着母亲的信。')
    assert repeated_passages(revision) == []
    assert coverage_report(revision, {}, []) == [
        dict(chapter=i, pov='unchecked', quote='', reason='', revision='revision') for i in (1,2)]


def test_coverage_requires_unique_evidence_and_all_chapters():
    revision = manuscript('我回到老屋。', '他说他早就知道了。', '我读完那封信。')
    data = dict(chapter_checks=[dict(chapter=1,pov='pass',quote='我回到老屋。'),
                                dict(chapter=2,pov='pass',quote='捏造证据')])
    assert [r['pov'] for r in coverage_report(revision,data,[])] == ['pass','unchecked','unchecked']
    data['chapter_checks'].append(dict(chapter=1,pov='pass',quote='我回到老屋。'))
    assert coverage_report(revision,data,[])[0]['pov'] == 'unchecked'


def test_scene_source_coverage_cannot_skip_unknown_opening():
    revision=manuscript('她在病床上闭上眼。\n我在电话里听他说母亲病重。')
    row=dict(chapter=1,pov='pass',quote='我在电话里听他说母亲病重。',
             segments=[dict(start=2,end=2,source='reported',quote='我在电话里听他说母亲病重。')])
    assert coverage_report(revision,dict(chapter_checks=[row]),[],require_segments=True)[0]['pov']=='unchecked'
    row['segments'].insert(0,dict(start=1,end=1,source='missing',quote='她在病床上闭上眼。'))
    assert coverage_report(revision,dict(chapter_checks=[row]),[],require_segments=True)[0]['pov']=='unchecked'


def test_specialist_reasoning_is_reserved_before_request(setup):
    import pytest
    from agent_runtime.v2.gateway import message_tokens, reasoning_allowance
    from agent_runtime.v2.store import Conflict
    store,settings=setup
    gateway,book,job=new_job(store,settings,lambda *a: pytest.fail('request exceeded hard token budget'))
    profile=job['snapshot']['profiles']['editor']
    payload={'JSON_CONTRACT':{'issues':[]}}
    messages,_,_=gateway.compile(job,'editor','pov_review',payload,profile['max_output'])
    budget=job['budget']
    budget['hard_tokens']=message_tokens(messages)+profile['max_output']+reasoning_allowance(profile,'pov_review')-1
    budget['base_tokens']=1000
    store.update_job(job['id'],budget=budget)
    with pytest.raises(Conflict,match='硬上限'):
        gateway.call(job['id'],'specialist','pov_review',payload,role='editor',json_mode=True)
    assert store.get('jobs',job['id'])['budget']['calls']==0


def test_verification_does_not_treat_applied_or_missing_as_fixed():
    old = '他心里暗自决定明天离开。'
    new = '他后来告诉我，那晚他决定第二天离开。'
    targets = [dict(id='issue',chapter=1,category='视角',before_hash=digest(old),revision='old')]
    assert verification_report(manuscript(new),targets,{})[0]['status'] == 'uncertain'
    row = dict(issue_id='issue',status='resolved',quote=new,preserved=True,no_regression=True)
    assert verification_report(manuscript(new),targets,dict(verifications=[row]))[0]['status'] == 'resolved'
    row['preserved'] = False
    assert verification_report(manuscript(new),targets,dict(verifications=[row]))[0]['status'] == 'uncertain'
    row.update(quote=old,preserved=True)
    assert verification_report(manuscript(old),targets,dict(verifications=[row]))[0]['status'] == 'unresolved'
    row['quote'] = '不存在'
    assert verification_report(manuscript(new),targets,dict(verifications=[row]))[0]['status'] == 'uncertain'


def test_repair_review_tracks_original_issue_and_replays_without_call(setup):
    store, settings = setup
    old = '他心里暗自决定明天离开。'
    new = '他站起身，我把门推开。'
    requests = []
    def transport(profile,messages,output,json_mode,task):
        payload = json.loads(messages[-1]['content'])
        requests.append(task)
        if task == 'repair':
            return response(json.dumps(dict(patches=[dict(before=old,after=new)])))
        if task == 'pov_review':
            return response(json.dumps(dict(issues=[],chapter_checks=[dict(chapter=1,pov='pass',quote=new,segments=[dict(start=1,end=1,source='direct',quote=new)])])))
        assert task == 'review'
        assert payload['待验证的原问题'][0]['id'] == 'original'
        return response(json.dumps(dict(issues=[],
            chapter_checks=[dict(chapter=1,pov='pass',quote=new)],
            verifications=[dict(issue_id='original',status='resolved',quote=new,preserved=True,no_regression=True,reason='信息来源已补足')]
        )))
    gateway, book, job = new_job(store,settings,transport,count=1)
    with store.tx() as db:
        b = store.get('books',book['id'],db)
        b['brief']['target_chars']=len(new)
        b['plan'] = dict(chapters=[dict(number=1,goal='作出决定',target_chars=len(new))])
        rev = store.revision(db,b,[dict(number=1,text=old,complete=True)],complete=True)
        store.put('books',b['id'],b,db)
    issue = dict(id='original',chapter=1,paragraph=1,quote=old,category='视角',status='confirmed',reason='越过知情范围')
    store.update_job(job['id'],stage='repair',revision=rev['id'],round=1,repair_queue=[1],issues=[issue])
    with SqliteSaver.from_conn_string(str(store.folder/'quality.sqlite')) as saver:
        engine = Engine(store,gateway,saver)
        engine.repair(dict(job_id=job['id']))
        # Extraction only derives memory; isolate the quality path without a paid/model extraction.
        store.update_job(job['id'],stage='review')
        engine.review(dict(job_id=job['id']))
        engine.review(dict(job_id=job['id']))
    final = store.get('jobs',job['id'])
    assert requests == ['repair','review','pov_review']
    assert final['quality_report']['verifications'][0]['status'] == 'resolved'
    assert final['verification_targets'] == []
    assert not store.projection(book['id'])['book']['quality_report']['stale']
    store.update_job(job['id'],status='paused')
    b = store.get('books',book['id'])
    store.edit(book['id'],b['version'],1,new+'我走出了门。')
    assert store.projection(book['id'])['book']['quality_report']['stale']
