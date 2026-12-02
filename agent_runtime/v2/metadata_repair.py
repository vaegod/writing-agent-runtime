"""Normal-worker correction of confirmed header facts, with independent checks."""
import re
from .primitives import Conflict, digest
from .lifecycle import change
from .workflow_review import body, evidence


def locked(instruction, field):
    name='标题' if field=='title' else '导语'
    return bool(re.search(r'(?:保留|保持|不改|不要改|不得改|禁止改).{0,10}'+name, instruction) or
        re.search(name+r'.{0,8}(?:保持不变|不得修改|不要修改)',instruction))


def repair_metadata(engine, state, job, book, revision):
    issues=[i for i in job['issues'] if i.get('chapter')==0 and i.get('status')=='confirmed'
        and i.get('target') in {'title','lead'} and not i.get('protected')]
    fields={i['target'] for i in issues if not locked(job['instruction'],i['target'])}
    op=f"{job['id']}:repair:{job['round']}:metadata:{revision['id']}"
    if job.get('supplement_attempts',{}).get('0'):
        op+=':supplement:'+str(job['supplement_attempts']['0'])
    aliases={i['id']:f'r{n+1}' for n,i in enumerate(issues)}
    before={field:revision.get(field,'') for field in ('title','lead')}
    payload=dict(作者要求=book['brief'],本次要求=job['instruction'],稿件标题=before['title'],稿件导语=before['lead'],
        正文=body(revision),可修改字段=sorted(fields),
        修订任务=[dict(id=aliases[i['id']],field=i['target'],reason=i['reason']) for i in issues],
        任务='仅纠正已确证的标题或导语事实冲突，以当前正文为准。不改变正文，不新增事件、来源或结局。只修改可修改字段；风格建议不是任务。返回字段完整before和after，before必须与输入对应字段逐字相同。不改的字段不列入changes；无法处理的任务说明原因。',
        JSON_CONTRACT=dict(changes=[dict(field='title/lead',before='当前完整字段原文',after='修正后完整字段')],
            unresolved_requests=[]))
    data=engine.gateway.structured(job['id'],op,'metadata_repair',payload,role='editor') if fields else dict(changes=[])
    after=dict(before);reason='未提出有效的标题导语修改';valid=bool(data.get('changes'));seen=set()
    for row in data.get('changes',[]):
        field=row.get('field');value=row.get('after')
        if field not in fields or field in seen or row.get('before')!=before.get(field) or not isinstance(value,str) or not value.strip():
            valid=False;reason='标题导语补丁范围、原文或格式无效';break
        if field=='title' and ('\n' in value or len(value.strip())>100):
            valid=False;reason='标题格式无效';break
        if len(value)>12000:valid=False;reason='标题导语字段过长';break
        seen.add(field);after[field]=value.strip()
    valid=valid and after!=before
    report=None
    if valid:
        candidate={**revision,**after}
        report=engine.gateway.structured(job['id'],op+':validate','metadata_check',dict(
            作者要求=book['brief'],本次要求=job['instruction'],修改前=before,修改后=after,正文=body(revision),
            修订任务=payload['修订任务'],
            任务='必须同时返回unapproved_change布尔字段及checks数组，不能遗漏。独立核对每项标题导语修订是否消除原事实冲突、保持正文已发生事件和结局。不把新标题消失旧词当作通过，不为新导语假设正文没有的事件。只引用当前正文整数段落编号。每项返回resolved/unresolved/uncertain，保留和无新增问题必须明确；无法核实不通过。正文完全没有修改，不提出风格偏好。',
            JSON_CONTRACT=dict(unapproved_change=False,checks=[dict(id=aliases[i['id']],status='resolved/unresolved/uncertain',
                preserved=True,no_regression=True,reason='当前正文依据',evidence=[dict(chapter=1,paragraph=1)]) for i in issues])),role='editor')
        valid=report.get('unapproved_change') is False
        for issue in issues:
            rows=[r for r in report.get('checks',[]) if r.get('id')==aliases[issue['id']]]
            row=rows[0] if len(rows)==1 else {}
            refs=[evidence(candidate,r) for r in row.get('evidence',[]) if isinstance(r,dict)]
            valid=valid and row.get('status')=='resolved' and row.get('preserved') is True and row.get('no_regression') is True
            valid=valid and bool(row.get('reason')) and bool(refs) and all(refs) and any(r['chapter']>0 for r in refs if r)
        reason='标题导语修改未取得完整的当前正文核验依据'
    def commit(db,current,target):
        if current['revision']!=revision['id'] or (target['candidate'] or target['accepted'])!=revision['id']:
            raise Conflict('标题导语依据已变化，保留响应')
        current['repair_queue']=current['repair_queue'][1:]
        current.setdefault('metadata_validations',[]).append(dict(revision=revision['id'],before=before,after=after,applied=bool(valid),report=report))
        if not valid:
            current.setdefault('failed_repairs',{})['0']=dict(chapter=0,reason=reason,issues=issues)
            engine.store.event(db,job['id'],'metadata_repair_unapplied',reason=reason)
            return dict(applied=False)
        targets={i['id']:i for i in current.get('verification_targets',[])}
        for issue in issues:
            targets[issue['id']]=dict(issue,before_hash=digest(before[issue['target']]),revision=revision['id'])
        current['verification_targets']=list(targets.values())
        target['title']=after['title'];target['plan']={**target['plan'],**after}
        rev=engine.store.revision(db,target,revision['chapters'],revision['facts'],job['id'],revision['complete'])
        change(current,revision=rev['id'],stage='repair')
        current.setdefault('failed_repairs',{}).pop('0',None)
        engine.store.event(db,job['id'],'metadata_repaired',revision=rev['id'],fields=sorted(seen),body_unchanged=True)
        return dict(applied=True,revision=rev['id'])
    engine.store.node_commit(job['id'],op,commit)
    return state
