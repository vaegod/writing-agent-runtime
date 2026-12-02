from copy import deepcopy
import json
from langgraph.checkpoint.sqlite import SqliteSaver
from test_v2_runtime import setup, new_job, response
from test_v2_bug_audit import seed_repair
from test_v2_editorial_acceptance import prepared, audit
from agent_runtime.v2.quality import evidence_span, canonical_review, grounded_pov, automatic_issue, verification_report, coverage_report
from agent_runtime.v2.editorial import automatic_audit, acceptance_state
from agent_runtime.v2.engine import Engine


def test_cross_paragraph_evidence_is_exact_unique_and_keeps_span():
    revision=dict(chapters=[dict(number=1,text='我离开办公室。\n顾延州坐在办公室中央，眉头紧锁。\n手机屏幕上的消息不断跳动。')])
    quote='顾延州坐在办公室中央，眉头紧锁。手机屏幕上的消息不断跳动。'
    span=evidence_span(revision,1,quote)
    assert span==dict(start=2,end=3,quote=quote.replace('。手机','。\n手机'))
    assert evidence_span(revision,1,quote.replace('眉头紧锁','十分不安')) is None
    duplicate=deepcopy(revision);duplicate['chapters'][0]['text']+='\n'+quote
    # A literal unique occurrence wins; two compact occurrences without a literal match are ambiguous.
    assert evidence_span(duplicate,1,quote.replace('。手机','。 \n手机')) is None


def test_reference_fallback_does_not_override_a_valid_span_or_accept_forged_permission():
    revision=dict(chapters=[dict(number=1,text='我坐下。\n林晚抬起头。\n她说了一句话。')])
    row=dict(chapter=1,quote_paragraph=1,quote='林晚抬起头。她说了一句话。',grounded_pov=True)
    found=canonical_review(revision,dict(issues=[row]))['issues'][0]
    assert found['paragraph']==2 and found['paragraph_end']==3
    assert 'grounded_pov' not in found


def test_real_named_narrator_and_foreign_memory_are_grounded_but_reported_memory_is_not():
    book=dict(brief=dict(pov='第一人称',narrator_name='主角'),plan=dict(narrator_name='林晚'))
    revision=dict(chapters=[dict(number=1,text='林晚坐在办公室。')])
    for quote in ('林晚坐在办公室。','顾延州想起那天的离婚。'):
        issue=dict(category='视角',defect_type='pov_leak',quote=quote)
        assert grounded_pov(issue,revision,book)
        assert automatic_issue({**issue,'grounded_pov':grounded_pov(issue,revision,book)})
    for quote in ('我读到他的日记，他想起那天的离婚。','他对我说：“林晚坐在办公室。”','那时我想起那天的离婚。'):
        assert not grounded_pov(dict(defect_type='pov_leak',quote=quote),revision,book)


def test_preferences_are_dismissed_but_incomplete_event_evidence_is_not():
    revision=dict(id='r',chapters=[dict(number=1,text='我不回头。\n我继续走。')])
    preference=dict(id='p',origin='model',category='重复',defect_type='replayed_event',quote='我不回头。',chapter=1,reason='需要丰富动作')
    unsupported=dict(id='u',origin='model',category='重复',defect_type='replayed_event',quote='我继续走。',chapter=1,reason='同一事件再次发生')
    rows=verification_report(revision,[preference,unsupported],dict(verifications=[
        dict(issue_id='p',status='unresolved',quote='我不回头。'),
        dict(issue_id='u',status='unresolved',quote='我继续走。')]))
    assert [r['status'] for r in rows]==['dismissed','unresolved']


def test_complete_coverage_uses_source_references_but_missing_segments_remains_unchecked():
    revision=dict(id='r',chapters=[dict(number=1,text='我坐下。\n顾延州把杯子递给我。')])
    row=dict(chapter=1,pov='pass',quote_paragraph=1,segments=[
        dict(start=1,end=2,source='direct',quote_paragraph=2,source_paragraph=1)])
    assert coverage_report(revision,dict(chapter_checks=[row]),[],True)[0]['pov']=='pass'
    row['segments'][0]['end']=1
    assert coverage_report(revision,dict(chapter_checks=[row]),[],True)[0]['pov']=='unchecked'


def test_automatic_audit_requires_all_dimensions_and_ready_evidence(setup):
    store,book,revision=prepared(setup)
    book['quality_report']=dict(revision=revision['id'],coverage=[dict(chapter=1,pov='pass')])
    data=dict(manuscript_audit=audit(revision))
    result=automatic_audit(book,revision,data,dict(state='ready'))
    assert result['state']=='passed' and result['origin']=='automatic_manuscript_review'
    assert automatic_audit(book,revision,data,dict(state='incomplete')) is None
    data['manuscript_audit']['dimensions'].pop()
    assert automatic_audit(book,revision,data,dict(state='ready')) is None


def test_finalization_rebinds_quality_and_acceptance_without_adopting(setup):
    store,book,revision=prepared(setup)
    original=store.jobs_for(book['id'])[0]
    store.update_job(original['id'],kind='revise',stage='finish',status='running',revision=revision['id'],
        issues=[],quality_report=dict(revision=revision['id'],content_hash=revision['hash'],coverage=[dict(chapter=1,pov='pass')]))
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        current['quality_report']=store.get('jobs',original['id'])['quality_report']
        current['editorial_acceptance']=automatic_audit(current,revision,dict(manuscript_audit=audit(revision)),dict(state='ready'))
        store.put('books',book['id'],current,db)
    from agent_runtime.v2.gateway import Gateway
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,Gateway(store,setup[1]),saver).finish(dict(job_id=original['id']))
    current=store.get('books',book['id']);final=store.get('revisions',current['candidate'])
    assert final['id']!=revision['id'] and final['hash']==revision['hash']
    assert current['quality_report']['revision']==final['id']
    assert acceptance_state(current,final)['state']=='passed'
    assert current['accepted'] is None


def test_full_author_repair_defers_dirty_memory_until_changed_chapter_is_extracted(setup):
    store,book,revision=prepared(setup)
    with store.tx() as db:
        current=store.get('books',book['id'],db);current['memory_dirty']=True
        store.put('books',book['id'],current,db)
    from agent_runtime.v2.gateway import Gateway,snapshot
    current=store.get('books',book['id'])
    gateway=Gateway(store,setup[1])
    job=store.create_job(book['id'],current['version'],'revise','第1章：修改明确的错误。',
        dict(base_calls=4,hard_calls=8,base_tokens=10000,hard_tokens=100000,hard_cost=None),
        'lazy-extract',snapshot(store.root,gateway.defaults()),chapter_scope=[1])
    assert job['stage']=='repair'
    assert not job.get('refresh_queue')
    assert job['defer_memory_refresh'] is True


def test_a_separate_preservation_ban_does_not_revoke_authorized_whole_chapter_scope():
    from agent_runtime.v2.repair_policy import whole_requested
    assert whole_requested('第3章：允许整章重组，不能再写成面试，不凭一支笔获得职位。')
    assert not whole_requested('第3章：不允许整章改写，只修改录用通知。')
    assert not whole_requested('第3章：请不要允许整章重组。')
    assert not whole_requested('第3章：不能整章重组，只修改录用通知。')


def test_placeholder_narrator_uses_plan_name_and_named_objects_are_not_subject_shifts():
    from agent_runtime.v2.control import pov_leads
    book=dict(brief=dict(pov='第一人称',narrator_name='主角'),plan=dict(narrator_name='林晚',characters=[]))
    revision=dict(id='r',chapters=[dict(number=1,text='林晚正坐在办公室里。\n他想让我低头，也想让林晚低头。')])
    leads=pov_leads(revision,book)
    assert len(leads)==1 and leads[0]['paragraph']==1
    assert not grounded_pov(dict(defect_type='pov_leak',quote='他想让林晚低头。'),revision,book)


def test_whole_reconstruction_uses_editor_and_one_source_copy(setup):
    seen=[]
    updated='我把离婚证收进包里，离开了登记窗口。'
    def transport(profile,messages,output,json_mode,task):
        payload=json.loads(messages[-1]['content']);seen.append((task,profile['model']))
        if task=='repair':
            assert profile['model']==gateway.defaults()['editor']['model']
            assert '旧章节计划（仅作参考）' not in payload
            assert '已有原文进展' not in payload
            assert '当前章节' in payload and '修订任务' in payload
            assert 'JSON_CONTRACT' not in payload
            return response(updated+'\nCHAPTER_END')
        if task=='repair_check':
            return response(json.dumps(dict(unapproved_change=False,preservation_quote=updated,
                request_checks=[dict(request_id=r['id'],status='resolved',preserved=True,quote=updated)
                    for r in payload['修订任务']])))
        raise AssertionError(task)
    store,settings=setup
    gateway,book,job=new_job(store,settings,transport,count=1)
    source=seed_repair(store,book,job,'我签了协议便离开。',[
        dict(id='author',chapter=1,paragraph=1,quote='我签了协议便离开。',category='作者要求',
            origin='author',status='confirmed',suggestion='第1章：允许整章重组。补齐领取离婚证的动作。')])
    store.update_job(job['id'],instruction='第1章：允许整章重组。补齐领取离婚证的动作。')
    with SqliteSaver.from_conn_string(':memory:') as saver:
        Engine(store,gateway,saver).repair(dict(job_id=job['id']))
    current=store.get('jobs',job['id'])
    assert current['stage']=='extract'
    assert store.get('revisions',current['revision'])['chapters'][0]['text']==updated
    assert [row[0] for row in seen]==['repair','repair_check']


def test_current_review_excludes_old_quotations_and_separate_audit_is_bound(setup):
    store,book,revision=prepared(setup)
    old='他的哭声在空旷的会议室里回荡。'
    with store.tx() as db:
        current=store.get('books',book['id'],db)
        current['editorial_targets']=[dict(id='old-scene',chapter=1,category='视角',quote=old,
            reason='核对旧的私下场景',related_evidence=[dict(chapter=1,quote=old)],origin='model')]
        store.put('books',book['id'],current,db)
    def transport(profile,messages,output,json_mode,task):
        payload=json.loads(messages[-1]['content'])
        assert old not in messages[-1]['content']
        if task=='review':
            assert '整稿验收原问题' not in payload
            assert 'manuscript_audit' not in payload['JSON_CONTRACT']
            return response(json.dumps(dict(issues=[],chapter_checks=[dict(chapter=1,pov='pass',
                quote_paragraph=1,segments=[dict(start=1,end=1,source='direct',quote_paragraph=1,source_paragraph=1)])])))
        assert task=='manuscript_audit'
        result=audit(revision)
        result['issue_decisions']=[dict(id='old-scene',status='resolved',reason='仅亲历当前场景',
            evidence=dict(chapter=1,quote=revision['chapters'][0]['text']))]
        return response(json.dumps(result))
    from agent_runtime.v2.gateway import Gateway,snapshot
    gateway=Gateway(store,setup[1],transport);book=store.get('books',book['id'])
    job=store.create_job(book['id'],book['version'],'review','审查当前版本',
        dict(base_calls=4,hard_calls=8,base_tokens=100000,hard_tokens=500000,hard_cost=None),
        'separate-current-audit',snapshot(store.root,gateway.defaults()))
    with SqliteSaver.from_conn_string(':memory:') as saver:
        engine=Engine(store,gateway,saver)
        engine.review(dict(job_id=job['id']))
        engine.finish(dict(job_id=job['id']))
    current=store.get('books',book['id'])
    assert acceptance_state(current,revision)['state']=='passed'
    assert current['editorial_acceptance']['origin']=='automatic_manuscript_review'
    assert current['accepted'] is None


def test_source_candidates_have_actual_presence_ids_not_default_first_paragraph():
    from agent_runtime.v2.quality import source_candidates
    r=dict(id='r',chapters=[dict(number=1,text='外面正在下雨。\n我拖着箱子走出来。')])
    found=source_candidates(r)[0]
    assert found['candidates']['direct']==[2] and found['paragraph_count']==2
    row=dict(chapter=1,pov='pass',quote_paragraph=1,segments=[
        dict(start=1,end=2,source='direct',quote_paragraph=1,source_paragraph=1)])
    assert coverage_report(r,dict(chapter_checks=[row]),[],True)[0]['pov']=='unchecked'
    row['segments'][0]['source_paragraph']=2
    assert coverage_report(r,dict(chapter_checks=[row]),[],True)[0]['pov']=='pass'


def test_a_characters_boast_is_not_an_objective_financial_contradiction():
    issue=dict(category='因果',defect_type='contradiction',quote='“我是这里最有钱的人！”',
        related_evidence=[dict(chapter=1,paragraph=1,quote='他的公司正在重组。')])
    assert not automatic_issue(issue)


def test_coverage_examples_use_per_chapter_source_evidence_and_actual_ranges():
    from agent_runtime.v2.stages.review import chapter_check_examples
    r=dict(chapters=[dict(number=1,text='风很大。\n我走进登记大厅。'),dict(number=2,text='我拖着箱子。')])
    rows=chapter_check_examples(r,[1,2])
    assert [x['segments'][0]['source_paragraph'] for x in rows]==[2,1]
    assert [x['segments'][0]['end'] for x in rows]==[2,1]
