"""Recheck a saved local proposal without repeating its model generation."""
import json
import re
from .primitives import Conflict, digest
from .response_contracts import ResponseContracts
from .repair_policy import normalize_dialogue_quotes, quote_errors
from .repair_brief import aggregate_checks
from .revision_safety import mechanical_report,source_context,fact_proof


def recheck_applied(store,db,job,book,revision,calls):
    """Recompute a saved semantic check against the already applied body."""
    contracts=ResponseContracts()
    for call in calls:
        if call['task']!='repair_check' or call['status']!='done':continue
        payload=json.loads(call['messages'][-1]['content'])
        source=store.get('revisions',call['input_revision'],db) if call.get('input_revision') else None
        if not source or source['book_id']!=book['id']:continue
        for number in job['local_review_scope']:
            before=source['chapters'][number-1]['text'];text=revision['chapters'][number-1]['text']
            if text==before or payload.get('修改前')!=before or payload.get('修改后')!=text:continue
            if not any(v.get('applied') and v.get('after_hash')==digest(text) for v in job.get('repair_validations',[]) if v['chapter']==number):continue
            try:check,_=contracts.parse(call['response'],'repair_check',payload)
            except (ValueError,TypeError):continue
            instruction=payload.get('本次要求',job['instruction'])
            safety=mechanical_report(before,text,revision['chapters'][number-2]['text'] if number>1 else '',instruction)
            if not safety['passed']:continue
            requests=payload.get('修订任务',[])
            checks,details=aggregate_checks(requests,check,text)
            facts=fact_proof(requests,job['issues'],check,text,source_context(revision,number,instruction))
            if not checks or any(r['status']!='resolved' or r['preserved'] is not True for r in checks) or any(r['status']!='resolved' for r in facts):continue
            ids={r['issue_id'] for r in checks}
            if not ids.issubset({i['id'] for i in job['issues'] if i['chapter']==number}):continue
            check=dict(check,effective_issue_checks=checks,request_report=details,fact_report=facts)
            job.setdefault('repair_validations',[]).append(dict(revision=revision['id'],chapter=number,
                after_hash=digest(text),report=check,applied=True,source_validation=call['id'],rechecked=True))
            for key in ('unapplied_author_requests','pending_author_requests'):
                job[key]=[r for r in job.get(key,[]) if r['id'] not in ids]
            failed=job.get('failed_repairs',{}).get(str(number))
            if failed and all(i['id'] in ids for i in failed.get('issues',[])):job['failed_repairs'].pop(str(number))
            job['pending_repair_checks']=[r for r in job.get('pending_repair_checks',[]) if r['chapter']!=number or
                '作者要求' not in r.get('reason','')]
            job.update(status='queued',stage='review',error=None,control=None,repair_queue=[],
                notice='已用保存的验收证据复核当前修改，正文保持原样，未新增模型请求。')
            store.event(db,job['id'],'applied_repair_rechecked',chapter=number,source_validation=call['id'],body_unchanged=True)
            return True
    return False


def recheck_saved(store, db, job, book):
    if job['status'] not in {'revision_incomplete','candidate_ready'} or not job.get('local_review_scope'):
        raise Conflict('只可复核已停止的局部修订任务')
    if book['candidate']!=job['revision'] or book['accepted']==job['revision']:
        raise Conflict('候选已变化或已采纳，不能应用旧响应')
    if store.active(db,book['id']):
        raise Conflict('请先结束该作品的活动任务')
    report=job.get('quality_report') or {}
    if report.get('plan_hash')!=digest(book['plan']) or report.get('requirements_hash')!=digest(book['brief']):
        raise Conflict('设定或作者要求已变化，不能应用旧响应')
    calls=[json.loads(r[0]) for r in db.execute('SELECT data FROM calls WHERE job_id=? ORDER BY rowid DESC',(job['id'],))]
    if any(c['status'] in {'pending','unknown'} for c in calls):
        raise Conflict('仍有结果未知请求，不能复用尚未确定的修改')
    revision=store.get('revisions',job['revision'],db)
    if recheck_applied(store,db,job,book,revision,calls):return
    contracts=ResponseContracts()
    for call in calls:
        if call['task']!='repair' or call['status']!='done':
            continue
        payload=json.loads(call['messages'][-1]['content'])
        number=payload.get('当前章节',{}).get('number')
        if number not in job['local_review_scope']:
            continue
        chapter=revision['chapters'][number-1]
        if payload['当前章节']['text']!=chapter['text']:
            raise Conflict('修改前正文已变化，旧补丁不能重放')
        prefix=call['id'].split(':json')[0]+':validate:json'
        verifier=next((c for c in calls if c['task']=='repair_check' and c['status']=='done' and c['id'].startswith(prefix)),None)
        if not verifier:
            continue
        try:
            data,_=contracts.parse(call['response'],'repair',payload)
            check,_=contracts.parse(verifier['response'],'repair_check',json.loads(verifier['messages'][-1]['content']))
        except (ValueError,TypeError):
            continue
        if data.get('protected_change') or data.get('replacement'):
            raise Conflict('保存响应包含未经允许的核心改动或整章替换')
        text=chapter['text']
        for patch in data['patches']:
            if 'before_evidence' in patch:
                from .repair_references import range_quote
                selected=range_quote(chapter['text'],patch['before_evidence'],number)
                if patch.get('before') and patch['before']!=selected:
                    raise Conflict('保存的段落范围与原文不一致')
                patch=dict(patch,before=selected or '')
            before,after=patch.get('before'),patch.get('after')
            if not isinstance(before,str) or not before or not isinstance(after,str) or text.count(before)!=1:
                raise Conflict('旧补丁不能唯一定位到当前正文')
            if before!=after:
                if len(''.join(chapter['text'].split()))>=500 and before.strip()==chapter['text'].strip() and after.strip():
                    raise Conflict('不能把整章替换当作局部补丁重放')
                text=text.replace(before,after,1)
        text,quote_edits=normalize_dialogue_quotes(text.strip())
        if text==chapter['text'] or not text or quote_errors(text)>quote_errors(chapter['text']) or text.rstrip('”"’\'')[-1:] not in '。！？.!?':
            raise Conflict('保存的补丁没有完整且有效的正文修改')
        for retained in book.get('retained_issues',[]):
            quote=retained.get('quote','')
            if quote and text.count(quote)!=chapter['text'].count(quote):
                raise Conflict('旧补丁触及作者保留原文，不能自动重放')
        requests=payload.get('修订任务',[])
        instruction=payload.get('本次要求',job.get('instruction',''))
        safety=mechanical_report(chapter['text'],text,revision['chapters'][number-2]['text'] if number>1 else '',instruction)
        if not safety['passed']:
            raise Conflict('保存响应仍有实际问题：'+'；'.join(r['reason'] for r in safety['failures']))
        checks,details=aggregate_checks(requests,check,text)
        facts=fact_proof(requests,job.get('issues',[]),check,text,source_context(revision,number,instruction))
        if any(f['status']=='unresolved' for f in facts):raise Conflict('保存响应仍与前章事实冲突，不能应用')
        for fact in facts:
            if fact['status']!='resolved':
                for row in details:
                    if row['request_id']==fact['request_id']:row.update(status='uncertain',reason=fact['reason'])
                for row in checks:
                    if row['issue_id']==fact['issue_id']:row.update(status='uncertain',reason=fact['reason'])
        if not checks or any(r['preserved'] is not True for r in checks):
            raise Conflict('保存的验收没有可核验的保留情节依据，不能应用')
        check=dict(check,effective_issue_checks=checks,request_report=details)
        job.setdefault('repair_validations',[]).append(dict(revision=revision['id'],chapter=number,
            after_hash=digest(text),report=check,applied=True,source_call=call['id'],source_validation=verifier['id']))
        chapters=list(revision['chapters']);chapters[number-1]={**chapter,'text':text}
        new=store.revision(db,book,chapters,[f for f in revision['facts'] if f.get('chapter')!=number],job['id'],revision['complete'])
        job['unapplied_author_requests']=[r for r in job.get('unapplied_author_requests',[]) if r['chapter']!=number]
        job.setdefault('failed_repairs',{}).pop(str(number),None)
        job['pending_author_requests']=[r for r in job.get('pending_author_requests',[]) if r['chapter']!=number]
        if any(r['status']!='resolved' for r in details):
            for issue in [i for i in job['issues'] if i.get('chapter')==number and i.get('origin')=='author']:
                job['pending_author_requests'].append(dict(issue,check_status='uncertain'))
            job.setdefault('pending_repair_checks',[]).append(dict(chapter=number,reason='保存响应已重新核对并应用，部分任务的验收引文不足，保留待核验'))
        job.update(revision=new['id'],stage='extract',extract_chapter=number,after_extract='repair',repair_queue=[],
            status='queued',error=None,control=None,repair_partial=None,
            notice='已复用保存的有效修改响应；正在整理修改章节记忆，未重复调用模型生成正文。')
        store.event(db,job['id'],'saved_repair_rechecked',chapter=number,source_call=call['id'],
                    source_validation=verifier['id'],revision=new['id'],quote_edits=quote_edits)
        return
    raise Conflict('没有可复核的完整局部修改及其验收响应')
