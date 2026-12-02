"""Normal worker workflow: adjudicate allegations, then audit current text separately."""
from copy import deepcopy
import re

from .primitives import digest, Conflict
from .gateway import FormatError
from .quality import anchored_quote, automatic_issue, grounded_pov, lines, coverage_report, source_candidates, source_choices, advisory_issue, normalize_issue, canonical_review, bind_current_issues, self_disavowed
from .efficiency import decision_key
from .review_stopping import expression_advisory
from .control import conflicting_event_evidence
from .editorial import DIMENSIONS, review_targets, checked_audit


def enabled(job):
    return job.get('workflow') == 'review_revise_accept'


def body(revision, numbers=None):
    return [dict(chapter=c['number'], paragraphs=[dict(id=i+1, text=p)
        for i, p in enumerate(lines(c['text']))]) for c in revision['chapters']
        if numbers is None or c['number'] in numbers]


def evidence(revision, ref):
    """Resolve an explicit current paragraph; never synthesize or paraphrase prose."""
    if not isinstance(ref, dict):
        return None
    n = ref.get('chapter')
    if type(n) is not int:
        return None
    if n == 0 and ref.get('field') in {'title', 'lead'}:
        quote = revision.get(ref['field'], '')
        return dict(chapter=0, field=ref['field'], quote=quote) if quote else None
    chapter = next((c for c in revision['chapters'] if c['number'] == n), None)
    if not chapter:
        return None
    p = ref.get('paragraph')
    if type(p) is int and 1 <= p <= len(lines(chapter['text'])):
        quote = lines(chapter['text'])[p-1]
        # The version-local integer id disambiguates repeated paragraphs.
        # A supplied quote still has to match this exact selected paragraph.
        if not ref.get('quote') or ref['quote']==quote:
            return dict(chapter=n, paragraph=p, quote=quote)
    if 'paragraph' not in ref and anchored_quote(revision, n, ref.get('quote')):
        return dict(chapter=n, paragraph=anchored_quote(revision, n, ref['quote']), quote=ref['quote'])
    return None


def batches(rows):
    groups = {}
    for row in rows:
        groups.setdefault(row.get('chapter', 0), []).append(row)
    numbers = sorted(groups)
    for offset in range(0, len(numbers), 3):
        yield [r for n in numbers[offset:offset+3] for r in groups[n]]


def phase(engine, job, name):
    with engine.store.tx() as db:
        current = engine.store.get('jobs', job['id'], db)
        current['workflow_phase'] = name
        engine.store.put('jobs', job['id'], current, db)


def call(engine, job, op, task, payload):
    try:
        return engine.gateway.structured(job['id'], op, task, payload, role='editor')
    except (FormatError, Conflict) as exc:
        if engine.store.get('jobs', job['id']).get('control'):
            raise
        with engine.store.tx() as db:
            engine.store.event(db, job['id'], 'workflow_check_unavailable', task=task, reason=str(exc))
        return None


def metadata_findings(engine, job, book, revision, op):
    """Keep header promises from being crowded out by body POV findings."""
    phase(engine,job,'metadata_verification')
    raw=call(engine,job,op+':metadata-promises','review',dict(
        作者要求=book['brief'],稿件标题=revision.get('title',''),稿件导语=revision.get('lead',''),正文=body(revision),
        任务='仅核对标题和导语的事实承诺与当前正文是否相容，不审正文语言，不改稿。完整读取当天、三天后、三年后等时间限定：导语起点在离婚当天时，三天后不能用正文三年后的事件兑现；标题说当天发生也必须在当天发生。核对人物身份、财产和结局承诺。明确矛盾才为clear，纯标题吸引力和表达偏好用preference，不编造后续事件来圆标题。零问题返回issues:[]。每项target只用title或lead，quote必须是对应当前字段的逐字原文，related_evidence引用实际正文。',
        JSON_CONTRACT=dict(issues=[dict(chapter=0,target='title/lead',quote='该字段当前逐字原文',category='因果',
            defect_type='contradiction/preference',certainty='clear/uncertain',protected=False,scope='paragraph',
            reason='具体承诺和正文的差异',suggestion='保留正文事实，仅纠正相应字段',
            related_evidence=[dict(chapter=1,paragraph=1,quote='正文事实原文')])]))) or {}
    result=[]
    for old in raw.get('issues',[]):
        field=old.get('target');quote=old.get('quote')
        if field not in {'title','lead'} or not isinstance(quote,str) or not quote or quote not in revision.get(field,''):
            continue
        row=dict(old,chapter=0,paragraph=0,revision=revision['id'],origin='model',status='pending')
        row['id']=digest(row)
        result.append(row)
    return result


def audit_findings(engine, job, book, revision, op):
    """Turn a failed independent audit into allegations, not direct prose edits."""
    prior=(job.get('quality_report') or {}).get('workflow_audit',{}).get('current_manuscript_audit') or {}
    objections=[dict(scope=key,**row) for key in ('chapters','dimensions') for row in prior.get(key,[])
        if row.get('status')=='needs_change']
    if not objections:
        return []
    phase(engine,job,'audit_findings_verification')
    raw=call(engine,job,op+':audit-findings','review',dict(
        作者要求=book['brief'],稿件标题=revision.get('title'),稿件导语=revision.get('lead'),正文=body(revision),
        待核验的验收意见=objections,
        任务='独立核对这些验收意见是否在当前正文成立；意见不是事实。只返回有当前原文支持、可在原有剧情内定向修复的真实问题，纯风格意见可以返回零问题。场景可推动信息、压力、选择、关系或后果，不要求每章都由主角主动反击。电话确认身份、新闻传达危机是既有信息来源，不得强制补造证物、见证或支线。正常时间跳跃、回忆及概括不等于矛盾。重复入录或同一动作无新结果再次发生是可检查的问题；需要相关的两处正文依据。不把某个比喻、缺少沉淀或戏剧性本身当事实缺陷。不要求重写结构。只提出实际最小问题，不改正文，不返回旧稿引文。',
        JSON_CONTRACT=dict(issues=[dict(chapter=1,quote_paragraph=1,quote='当前原文',category='视角/重复/因果/称谓',
            defect_type='pov_leak/replayed_event/contradiction/identity_name/preference',certainty='clear/uncertain',
            protected=False,scope='paragraph',reason='原文实际缺陷',suggestion='最小处理范围',
            related_evidence=[dict(chapter=1,paragraph=2,quote='另一处当前事实')])]))) or {}
    result=[]
    for raw_issue in canonical_review(revision,raw).get('issues',[]):
        if raw_issue.get('chapter') not in {c['number'] for c in revision['chapters']} or not raw_issue.get('quote'):
            continue
        row=normalize_issue(raw_issue)
        row.update(id=digest(row),revision=revision['id'],status='pending',origin='model',review_source='audit_followup')
        result.append(row)
    return result


def adjudicate(engine, job, book, revision, issues, op):
    phase(engine, job, 'issue_adjudication')
    checks = []
    eligible = [i for i in issues if i['status'] in {'pending', 'confirmed'}
        and i.get('origin') in {'model', 'pov_rule', 'event_memory'} and type(i.get('chapter')) is int
        and not i.get('committee_finding_id')
        and not expression_advisory(i)]
    by_id = {}
    cache = engine.store.get('jobs', job['id']).get('review_reuse', {}).get('decisions', {})
    candidates, additions, reused = [], {}, []
    for issue in eligible:
        if self_disavowed(issue):
            checked = dict(id=issue['id'], disposition='uncertain', valid=False, revision=revision['id'],
                evidence=[], reason='问题数组与无缺陷理由冲突，保留待核验，不触发自动改稿', origin='program')
        else:
            cached = cache.get(decision_key(job, book, revision, issue), {})
            refs = [evidence(revision, e) for e in cached.get('evidence', [])]
            if (cached.get('valid') and cached.get('disposition') in {'confirmed','dismissed','advisory'}
                    and refs and all(refs)):
                checked = dict(cached, id=issue['id'], revision=revision['id'], evidence=refs,
                    reused_from_revision=cached.get('revision'))
                reused.append(issue['id'])
            else:
                candidates.append(issue)
                continue
        checks.append(checked)
        by_id[issue['id']] = checked
    for batch in batches(candidates):
        aliases={i['id']:f'c{n+1}' for n,i in enumerate(batch)}
        numbers = {i['chapter'] for i in batch}
        if 0 in numbers:numbers.update(c['number'] for c in revision['chapters'])
        numbers.update(e.get('chapter') for i in batch for e in i.get('related_evidence', [])
            if type(e.get('chapter')) is int)
        result = call(engine, job, op + ':judge:' + digest([i['id'] for i in batch]), 'issue_adjudicate', dict(
            任务='逐项裁定审稿指控是否成立。指控是待核验说法，不是正文事实。只用当前正文；明确回忆、当场展示、人物指责和合理时间过渡不是越界或矛盾。离开但未回头仍可听到身后声音；主角的主观感受、愿望和明确推测不是确知他人内心。必须核对指控中所说的动作或心理是否真的存在于当前正文，不能把旧稿已经删除的内容套到新段落上。引用普通对话不能证明该段仍有私人回忆。区分confirmed明确缺陷、dismissed误报、advisory表达偏好、uncertain无法核实；不要求凑问题。每项给出本章真实段落编号作为依据，不补造见证、来源或事件，不修改正文。',
            作者要求=book['brief'], 稿件标题=revision.get('title'), 稿件导语=revision.get('lead'),
            正文=body(revision, numbers),
            待核验指控=[dict({k:i.get(k) for k in ('chapter','target','quote','category','defect_type','reason','suggestion','related_evidence')},id=aliases[i['id']]) for i in batch],
            JSON_CONTRACT=dict(decisions=[dict(id=aliases[i['id']], disposition='confirmed/dismissed/advisory/uncertain',
                reason='基于当前上下文的裁定，最多80字', evidence=([dict(chapter=0,field=i['target']),dict(chapter=1,paragraph=1)]
                    if i.get('target') in {'title','lead'} else [dict(chapter=i['chapter'],paragraph=i.get('paragraph',1))]))
                for i in batch]))) or {}
        for issue in batch:
            matches = [r for r in result.get('decisions', []) if isinstance(r, dict) and r.get('id') == aliases[issue['id']]]
            row = matches[0] if len(matches) == 1 else {}
            refs = [evidence(revision, e) for e in row.get('evidence', [])] if isinstance(row.get('evidence'), list) else []
            valid = bool(refs) and all(refs) and any(e['chapter'] == issue['chapter'] for e in refs)
            valid = valid and bool(row.get('reason')) and row.get('disposition') in {'confirmed','dismissed','advisory','uncertain'}
            contradictory = row.get('disposition') == 'confirmed' and self_disavowed(row)
            if contradictory:
                valid = False
            checked = dict(id=issue['id'], disposition=row['disposition'] if valid else 'uncertain',
                reason=('裁定确认与无缺陷理由冲突，保留待核验' if contradictory else
                    row.get('reason') if valid else '模型未提供唯一、有效的当前原文依据'),
                evidence=refs if valid else [], valid=valid,revision=revision['id'])
            checks.append(checked)
            by_id[issue['id']] = checked
            if valid and checked['disposition'] in {'confirmed','dismissed','advisory'}:
                additions[decision_key(job, book, revision, issue)] = checked
    if additions or reused:
        with engine.store.tx() as db:
            current = engine.store.get('jobs', job['id'], db)
            saved = current.setdefault('review_reuse', {}).setdefault('decisions', {})
            saved.update(additions)
            current['review_reuse']['decisions'] = dict(list(saved.items())[-128:])
            if reused:
                stats = current.setdefault('efficiency_stats', {})
                stats['adjudications_reused'] = stats.get('adjudications_reused', 0) + len(reused)
                engine.store.event(db, job['id'], 'review_decisions_reused', issues=reused, revision=revision['id'])
            engine.store.put('jobs', job['id'], current, db)
    output = []
    for old in issues:
        issue = normalize_issue(old)
        if issue.get('status') not in {'invalid','retained','resolved'} and expression_advisory(issue):
            issue.update(status='dismissed', advisory=True)
        check = by_id.get(issue['id'])
        if check:
            issue['adjudication'] = check
            if issue.get('target') in {'title','lead'}:
                from .metadata_repair import locked
                issue['metadata_authorized']=not locked(job['instruction'],issue['target'])
            if (check['disposition']=='confirmed' and check['valid'] and issue.get('defect_type')=='identity_name'
                    and book['brief'].get('pov','第一人称') in {'第一人称','first_person'}
                    and re.search(r'第一人称|主角自称|第三人称|叙述者',issue.get('reason','')+check['reason'])):
                # Self-reference is a POV correction, not a rename of another character.
                issue.update(category='视角',defect_type='pov_leak')
            if check['disposition'] in {'dismissed', 'advisory'} or expression_advisory(issue):
                issue.update(status='dismissed', advisory=check['disposition'] == 'advisory' or expression_advisory(issue))
            else:
                issue['grounded_pov'] = grounded_pov(issue, revision, book)
                allowed = automatic_issue(issue) and not issue.get('protected') and not conflicting_event_evidence(issue, revision)
                issue['status'] = 'confirmed' if check['disposition'] == 'confirmed' and allowed else 'pending'
        output.append(issue)
    return output, checks


def reconcile_verifications(engine, job, book, revision, targets, verifications, op):
    """Arbitrate disagreement on the same saved text; neither prior verdict wins."""
    disputed=[]
    for row in verifications:
        if row['status'] not in {'unresolved','uncertain'}:
            continue
        chapter=next((c for c in revision['chapters'] if c['number']==row['chapter']),None)
        proofs=[v for v in job.get('repair_validations',[]) if v.get('applied') and chapter
            and v.get('chapter')==row['chapter'] and v.get('after_hash')==digest(chapter['text'])]
        if any(check.get('issue_id')==row['issue_id'] and check.get('status')=='resolved'
                and check.get('preserved') is True for v in proofs
                for check in v.get('report',{}).get('effective_issue_checks',[])):
            disputed.append(row)
    if not disputed:
        return verifications
    phase(engine,job,'verification_reconciliation')
    aliases={r['issue_id']:f'v{n+1}' for n,r in enumerate(disputed)}
    numbers={r['chapter'] for r in disputed}
    numbers.update(n for r in disputed for n in [r['chapter']-1,r['chapter']+1] if n>0)
    result=call(engine,job,op+':verification-dispute','verification_adjudicate',dict(
        作者要求=book['brief'],正文=body(revision,numbers),
        待核验=[dict(id=aliases[r['issue_id']],chapter=r['chapter'],
            原问题={k:t.get(k) for k in ('reason','suggestion','category','defect_type')},
            分歧=r['reason']) for r in disputed for t in targets if t['id']==r['issue_id']],
        任务='局部核验与整稿复查对同一版本结论不一致。独立核对当前上下文，不能默认任何旧结论正确。合理的外部表情观察及明确推测不是直接读取内心；需要检查原问题是否真正消失和是否产生新问题，不把原句消失当作修复。不添加新表达偏好。返回resolved/unresolved/uncertain，无法证实则uncertain。',
        JSON_CONTRACT=dict(verifications=[dict(id=aliases[r['issue_id']],status='resolved/unresolved/uncertain',
            preserved=True,no_regression=True,reason='当前依据',evidence=dict(chapter=r['chapter'],paragraph=1)) for r in disputed]))) or {}
    updated={r['issue_id']:dict(r) for r in verifications}
    for old in disputed:
        matches=[r for r in result.get('verifications',[]) if isinstance(r,dict) and r.get('id')==aliases[old['issue_id']]]
        row=matches[0] if len(matches)==1 else {}
        ref=evidence(revision,row.get('evidence'))
        valid=ref and ref['chapter']==old['chapter'] and row.get('status') in {'resolved','unresolved','uncertain'} and bool(row.get('reason'))
        status=row['status'] if valid else 'uncertain'
        if status=='resolved' and (row.get('preserved') is not True or row.get('no_regression') is not True):
            status='uncertain'
        updated[old['issue_id']].update(status=status,reason=row.get('reason') if valid else '分歧裁决未取得当前正文依据',
            reconciliation='independent',quote=ref['quote'] if valid else '',paragraph=ref.get('paragraph') if valid else None)
    return [updated[r['issue_id']] for r in verifications]


def keyed_source_examples(revision,numbers):
    from .stages.review import source_quote_examples
    rows=source_quote_examples(revision,numbers)
    choices=source_choices(revision)
    for row in rows:
        pick=next(((key,c) for key,c in choices.items() if c['chapter']==row['chapter'] and c['source']=='direct'),None)
        if pick:
            segment=row['segments'][0]
            segment.pop('source_quote',None)
            segment.update(source='direct',source_key=pick[0],quote_paragraph=pick[1]['paragraph'])
    return rows


def reconcile_verification_issues(engine,job,book,revision,issues,targets,verifications,op):
    """Never authorize a new repair using a judgment about an older body."""
    candidates=[]
    for row in verifications:
        if row.get('status')!='unresolved' or not row.get('paragraph'):continue
        target=next(t for t in targets if t['id']==row['issue_id'])
        if target.get('protected') or any(i.get('chapter')==row['chapter'] and i.get('quote')==row['quote']
            and i.get('status')=='confirmed' for i in issues):continue
        current=dict(target,revision=revision['id'],quote=row['quote'],paragraph=row['paragraph'],
            reason=row['reason'],status='pending' if target.get('origin')=='model' else 'confirmed')
        current=bind_current_issues([current],revision)[0]
        current.pop('adjudication',None)
        current.pop('grounded_pov',None)
        candidates.append(current)
    if not candidates:return issues,verifications,[]
    judged,checks=adjudicate(engine,job,book,revision,candidates,op+':verification-current')
    updated={r['issue_id']:dict(r) for r in verifications}
    for item in judged:
        item.update(requirements_hash=digest(book['brief']),plan_hash=digest(book['plan']))
        check=item.get('adjudication') or {}
        if item.get('origin')=='model' and check.get('valid') and check.get('disposition') in {'dismissed','advisory'}:
            proof=next((r for r in check['evidence'] if r['chapter']==item['chapter']),None)
            updated[item['id']].update(status='dismissed',reason=check['reason'],quote=proof['quote'],
                paragraph=proof.get('paragraph'),reconciliation='current_body_adjudication')
        issues.append(item)
    return issues,[updated[r['issue_id']] for r in verifications],checks


def reconcile_coverage(engine,job,book,revision,issues,coverage,op):
    """A dismissed allegation cannot leave its old chapter failure unexamined."""
    from .stages.review import source_quote_examples
    candidates=[r for r in coverage if r['pov']=='unchecked' or (r['pov']=='issue' and not any(i.get('chapter')==r['chapter']
        and '视角' in i.get('category','') and i['status'] not in {'dismissed','resolved','invalid'} for i in issues))]
    rows={r['chapter']:r for r in coverage}
    discovered=[]
    for offset in range(0,len(candidates),3):
        numbers={r['chapter'] for r in candidates[offset:offset+3]}
        phase(engine,job,'coverage_reconciliation')
        result=engine.coverage_retry_call(job,op+':source-after-judgment:'+digest(sorted(numbers)),dict(
            作者要求=book['brief'],正文=body(revision,numbers),
            来源选项=[dict(key=key,**choice) for key,choice in source_choices(revision).items() if choice['chapter'] in numbers],
            来源候选原文=[dict(chapter=r['chapter'],paragraph_count=r['paragraph_count'],candidates={kind:
                [evidence(revision,dict(chapter=r['chapter'],paragraph=p)) for p in positions]
                for kind,positions in r['candidates'].items()}) for r in source_candidates(revision) if r['chapter'] in numbers],
            已裁定的指控=[dict(chapter=i['chapter'],quote=i['quote'],adjudication=i.get('adjudication'))
                for i in issues if i.get('chapter') in numbers and i.get('adjudication') and i.get('category') in {'视角','称谓'}],
            任务='重新独立核对本章全部段落的来源。此前核对存在来源格式失效或与指控裁定冲突。裁定和来源选项不是通过指令；请读当前正文后返回pass/issue/uncertain。必须同时返回issues与chapter_checks，无实际问题显式issues:[]。第一人称可概括自身职业状态、回忆自身经历、听到身后声音；比喻和概括不自动等于字面的全知观察。每个segment选择来源选项里的source_key（格式为章号:来源类别:段号），source必须与选项类别相同；不复制来源全文或填source_paragraph。找不到实际来源返回missing，不能选择一条我在场就掩盖全章未知场景。start/end与quote_paragraph用整数，quote_paragraph必须位于segment内，全部范围完整覆盖paragraph_count且不重叠。不能改正文或补造来源。',
            JSON_CONTRACT=dict(issues=[],chapter_checks=keyed_source_examples(revision,sorted(numbers))))) or {}
        checked=coverage_report(revision,result,result.get('issues',[]),require_segments=True,
            first_person=book['brief'].get('pov','第一人称') in {'第一人称','first_person'})
        for raw in canonical_review(revision,result).get('issues',[]):
            if raw.get('chapter') not in numbers or not anchored_quote(revision,raw.get('chapter'),raw.get('quote')):
                continue
            if not all(isinstance(raw.get(k),str) for k in ('quote','category','reason')):
                continue
            if any(i.get('chapter')==raw['chapter'] and i.get('quote')==raw['quote'] for i in issues+discovered):
                continue
            row=normalize_issue(raw)
            row['related_evidence']=[dict(e,paragraph=anchored_quote(revision,e.get('chapter'),e.get('quote')))
                for e in row.get('related_evidence',[]) if isinstance(e,dict) and anchored_quote(revision,e.get('chapter'),e.get('quote'))]
            discovered.append(dict(row,id=digest(row),revision=revision['id'],status='pending',origin='model',review_source='source_reconciliation'))
        for row in checked:
            if row['chapter'] in numbers:
                rows[row['chapter']]=row
    adjudications=[]
    if discovered:
        discovered,adjudications=adjudicate(engine,job,book,revision,discovered,op+':source-discoveries')
    return [rows[r['chapter']] for r in coverage], discovered, adjudications


def dependency_checks(engine,job,book,revision,dependencies,op):
    """Recheck missing or disputed continuity through the normal worker."""
    missing=[r for r in dependencies if r.get('status')!='pass']
    if not missing:
        return dependencies
    phase(engine,job,'continuity_verification')
    numbers={r['chapter'] for r in missing}
    numbers.update(n for r in missing for n in r.get('changed_chapters',[]))
    raw=call(engine,job,op+':continuity-check','dependency_review',dict(
        作者要求=book['brief'],正文=body(revision,numbers),
        待核验承接=[dict(chapter=r['chapter'],changed_chapters=r.get('changed_chapters',[])) for r in missing],
        任务='逐项核对当前章节与此前章节的时间、职业、人物关系、地点、知情范围和既成后果是否相容。只判断明确事实冲突，缺少成长细节、接人预约、逐步解释不是矛盾；正常三年等时间跳跃允许状态变化。不能把当前章节仍未描写的中间过程当成缺陷。返回pass/issue/uncertain，并引用当前待核验章节的整数段落编号；引文由程序取实际原文。不改正文。',
        JSON_CONTRACT=dict(dependency_checks=[dict(chapter=r['chapter'],status='pass/issue/uncertain',
            reason='对照当前前后文的依据，最多80字',evidence=dict(chapter=r['chapter'],paragraph=1)) for r in missing]))) or {}
    updated={r['chapter']:r for r in dependencies}
    for old in missing:
        matches=[r for r in raw.get('dependency_checks',[]) if isinstance(r,dict) and r.get('chapter')==old['chapter']]
        row=matches[0] if len(matches)==1 else {}
        ref=evidence(revision,row.get('evidence'))
        valid=ref and ref['chapter']==old['chapter'] and bool(row.get('reason')) and row.get('status') in {'pass','issue','uncertain'}
        updated[old['chapter']]=dict(old,status=row['status'] if valid else 'unchecked',
            quote=ref['quote'] if valid else '',reason=row['reason'] if valid else '承接核验未返回有效的当前段落证据')
    return [updated[r['chapter']] for r in dependencies]


def canonical_audit(revision, audit):
    if not isinstance(audit, dict):
        return None
    result = deepcopy(audit)
    for key in ('chapters', 'dimensions'):
        for row in result.get(key, []):
            refs = row.get('evidence', [])
            mapped = [evidence(revision, r) for r in refs] if isinstance(refs, list) else []
            if not mapped or not all(mapped):
                raise ValueError('整稿验收引用了无效段落编号')
            row['evidence'] = mapped
    return result


def fallback_ref(revision, target):
    n = target.get('chapter')
    if type(n) is not int or not any(c['number'] == n for c in revision['chapters']):
        n = revision['chapters'][0]['number']
    return evidence(revision, dict(chapter=n, paragraph=1))


def historical_decisions(engine, job, book, revision, op):
    """Historical allegations are absent from the independent whole-book audit."""
    phase(engine, job, 'history_verification')
    targets = review_targets(book)
    output = {}
    pending = []
    for target in targets:
        check = target.get('adjudication') or {}
        if target.get('revision') == revision['id'] and check.get('valid') and check.get('disposition') in {'dismissed','advisory'} and any(e.get('chapter',0)>0 for e in check.get('evidence',[])):
            proof=next(e for e in check['evidence'] if e.get('chapter',0)>0)
            output[target['id']] = dict(id=target['id'], status='dismissed', reason=check['reason'], evidence=proof)
        elif target.get('status') == 'invalid' and target.get('revision')==revision['id']:
            output[target['id']] = dict(id=target['id'], status='dismissed', reason='原指控没有有效当前原文依据，不能作为修改任务',
                evidence=fallback_ref(revision, target))
        else:
            pending.append(target)
    for batch in batches(pending):
        numbers = {i.get('chapter') for i in batch}
        if 0 in numbers:numbers.update(c['number'] for c in revision['chapters'])
        numbers.update(n-1 for n in list(numbers) if type(n) is int and n>1)
        numbers.update(n+1 for n in list(numbers) if type(n) is int and n<len(revision['chapters']))
        aliases={i['id']:f'c{n+1}' for n,i in enumerate(batch)}
        result = call(engine, job, op + ':history:' + digest([i['id'] for i in batch]), 'history_adjudicate', dict(
            任务='只核验给出的历史审稿意见是否在当前正文仍然成立。旧引文与指控均不是当前事实；quote_present只是字符串检查，不是语义通过结论。原句消失后仍须核对问题是否消失、必要事件是否保留、是否引入矛盾。已修复用resolved，误报或纯风格意见用dismissed，仍有实际缺陷用needs_change，无法判断用uncertain。普通呼喊姓名、不同阶段的谈话、正常回忆、概括、未逐步交代接应或到场不等于事实错误。请结合提供的相邻章节核对已有铺垫与新后果。逐项引用提供的当前正文真实段落编号，不能复制旧引文作当前证据，不改稿，不建议补造来源。',
            作者要求=book['brief'],稿件标题=revision.get('title'),稿件导语=revision.get('lead'),正文=body(revision, numbers),
            历史指控=[dict(id=aliases[i['id']], chapter=i.get('chapter'),target=i.get('target'),category=i.get('category'), reason=i.get('reason'),
                old_quote=i.get('quote'), quote_present=bool(i.get('quote')) and any(i['quote'] in c['text']
                    for c in revision['chapters'] if c['number']==i.get('chapter')),
                protected=i.get('protected', False)) for i in batch],
            JSON_CONTRACT=dict(issue_decisions=[dict(id=aliases[i['id']], status='resolved/dismissed/retained/needs_change/uncertain',
                preserved=True, no_regression=True, reason='核验依据，不超过80字',
                evidence=dict(chapter=i.get('chapter') or 1, paragraph=1)) for i in batch]))) or {}
        for target in batch:
            matches = [r for r in result.get('issue_decisions', []) if isinstance(r, dict) and r.get('id') == aliases[target['id']]]
            row = matches[0] if len(matches)==1 else {}
            ref = evidence(revision, row.get('evidence'))
            valid = ref and ref['chapter'] in numbers and bool(row.get('reason'))
            status = row.get('status') if valid else 'uncertain'
            if status not in {'resolved','dismissed','retained','needs_change','uncertain'}:
                status = 'uncertain'
            if status=='resolved' and (row.get('preserved') is not True or row.get('no_regression') is not True):
                status='uncertain'
            if status=='dismissed' and target.get('origin')=='author':
                status='uncertain'
            output[target['id']] = dict(id=target['id'], status=status,
                reason=row['reason'] if valid else '历史问题未取得有效模型核验，保留待核验',
                evidence=ref or fallback_ref(revision, target))
    return [output[t['id']] for t in targets]


def audit(engine, job, book, revision, op):
    phase(engine, job, 'manuscript_acceptance')
    payload = dict(
        任务='独立通读当前稿，核对每章与六个维度。不读取历史审稿意见，也不推测旧稿。返回pass/needs_change/uncertain。needs_change只用于可定位的事实矛盾、视角越界、同一事件无新后果重演、错字病句及重复入录；不把风格偏好当事实缺陷。场景可推动信息、压力、选择、关系或后果，不要求每章都主动反击。电话确认身份、新闻报告危机是原稿已有来源，不要求另补证物或见证。合理的时间跳跃和正常回忆不构成逻辑断裂。语言维度检查真实病句、错字、混乱指代和机械重复，不仅因使用某个比喻或台词套路就否决。时间或事实矛盾必须比较当前两处不相容的事实；完整读取标题当天及导语三天后等限定词，不能只看到后文跪求就声称兑现时间承诺。纯风格改进放advisories，不改正文，不强迫重写结构。每条结论引用正文真实段落编号，标题导语证据可用chapter=0及field=title/lead。正文之外的编号副本不是另一次事件。每条reason不超过80字，summary不超过150字。',
        作者要求=book['brief'], 本次要求=job['instruction'], 稿件标题=revision.get('title'),
        稿件导语=revision.get('lead'), 正文=body(revision),
        JSON_CONTRACT=dict(summary='当前独立整稿结论', chapters=[dict(chapter=c['number'],
            status='pass/needs_change/uncertain', reason='当前本章依据', evidence=[dict(chapter=c['number'],paragraph=1)])
            for c in revision['chapters']], dimensions=[dict(name=name, status='pass/needs_change/uncertain',
            reason='当前全文依据', evidence=[dict(chapter=1,paragraph=1)]) for name in sorted(DIMENSIONS)], issue_decisions=[],advisories=[]))
    raw = call(engine, job, op + ':audit-current', 'manuscript_audit', payload)
    try:
        prepared = canonical_audit(revision, raw)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        retry = call(engine, job, op + ':audit-current-references', 'manuscript_audit',
            dict(payload, 程序未通过原因=str(exc), 修复要求='重新核对，证据只填当前正文已有的整数paragraph；每章和六个维度都须返回。'))
        try:
            prepared = canonical_audit(revision, retry)
        except (ValueError, TypeError, KeyError, AttributeError):
            prepared = None
    decisions = historical_decisions(engine, job, book, revision, op)
    if prepared is not None:
        prepared['issue_decisions'] = decisions
    diagnostic = None
    try:
        if prepared is not None:
            diagnostic = checked_audit(book, revision, dict(prepared, reviewer='系统独立整稿验收模型'))
            diagnostic['origin']='normal_worker_diagnostic'
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        diagnostic = dict(state='pending', reason=str(exc))
    return prepared, dict(current_manuscript_audit=raw, issue_decisions=decisions,
        audit_validation=diagnostic, origin='normal_worker_workflow', revision=revision['id'])


def result(book, revision, job, input_revision):
    from .editorial import acceptance_state
    quality = job.get('quality_report') or {}
    validation = quality.get('workflow_audit', {}).get('audit_validation') or {}
    before = job.get('workflow_input_revision')
    previous={c['number']:c['text'] for c in input_revision['chapters']}
    changed=[c['number'] for c in revision['chapters'] if c['text']!=previous.get(c['number'])]
    judged={row['id']:row for report in job.get('quality_history',[]) for row in report.get('adjudications',[])}
    decisions=quality.get('workflow_audit',{}).get('issue_decisions',[])
    return dict(origin='normal_worker_workflow', job_id=job['id'], input_revision=before,
        output_revision=revision['id'], review_completed=bool(quality),
        adjudicated=len(judged),
        repairs_applied=changed,
        metadata_changed=[field for field in ('title','lead') if revision.get(field)!=input_revision.get(field)],
        validated_repairs=[v['chapter'] for v in job.get('repair_validations', []) if v.get('applied')],
        repair_rounds=job.get('round',0), coverage_passed=sum(c.get('pov')=='pass' for c in quality.get('coverage', [])),
        continuity_passed=sum(r.get('status')=='pass' for r in quality.get('dependencies',[])),
        continuity_checks=len(quality.get('dependencies',[])),
        history_resolved=sum(r.get('status') in {'resolved','dismissed'} for r in decisions),
        history_checks=len(decisions),
        chapters=len(revision['chapters']), manuscript_audit=validation.get('state','not_run'),
        acceptance=acceptance_state(book,revision)['state'],
        pending_chapters=job.get('revision_result', {}).get('chapters', []))
