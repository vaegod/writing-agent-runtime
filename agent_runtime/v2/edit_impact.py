"""Conservative author-edit scope. Missing dependency edges never prove independence."""
from copy import deepcopy
from pathlib import Path
import re

from .primitives import digest
from .lifecycle import change
from .quality import coverage_report, lines, locate_patch


POLICY_HASH = digest(Path(__file__).read_text(encoding='utf-8'))


def text_hash(chapters):
    return digest([(c['number'],c['text']) for c in chapters])


def requirements_hash(book):
    return digest([book.get('brief'),book.get('plan')])


def formatting_only(before, after):
    """Only blank lines and line-edge whitespace; never join words or paragraphs."""
    old={c['number']:c['text'] for c in before}
    return set(old)=={c['number'] for c in after} and all(
        lines(old[c['number']])==lines(c['text']) for c in after)


def make_plan(book, old, chapters):
    from .story import valid_fact
    prior={c['number']:c for c in old['chapters']}
    changed=[c['number'] for c in chapters if c['text']!=prior[c['number']]['text']]
    formatted=[c['number'] for c in chapters if c['number'] in changed and
               lines(c['text'])==lines(prior[c['number']]['text'])]
    semantic=sorted(set(changed)-set(formatted))
    edges={c['number']:set() for c in chapters}
    for fact in old.get('facts',[]):
        if (not valid_fact(fact,old['chapters']) or not fact.get('quote') or
                fact['quote'] not in prior[fact['chapter']]['text']):continue
        for dep in fact.get('dependencies',[]):
            if type(dep['chapter']) is int and dep['chapter'] in edges and fact['chapter'] in edges:
                edges[dep['chapter']].add(fact['chapter'])
    affected=set(semantic)
    while True:
        expanded=affected|{n for source in affected for n in edges.get(source,())}
        if expanded==affected:break
        affected=expanded
    # Extraction is selective (at most 12 facts/chapter), so absent edges are unknown.
    downstream={c['number'] for c in chapters if semantic and c['number']>min(semantic)}
    unknown=downstream-affected-set(semantic)
    return dict(schema=1,policy=POLICY_HASH,source_revision=old['id'],
        content_hash=text_hash(chapters),requirements_hash=requirements_hash(book),
        changed_chapters=changed,formatting_chapters=formatted,semantic_chapters=semantic,
        dependent_chapters=sorted(affected-set(semantic)),unknown_context_chapters=sorted(unknown),
        model_refresh_chapters=sorted(affected),local_index_chapters=sorted(unknown),
        review_chapters=sorted(affected|unknown),
        boundary_chapters=sorted({n for c in semantic for n in (c-1,c+1) if n in prior}),
        final_full_review_required=True,
        reason='缺失依赖边不等于无影响；不明后章仅免费重建原文索引，仍保留承接复查与语义待核验。')


def plan_valid(plan, book, revision):
    return bool(plan and plan.get('schema')==1 and plan.get('policy')==POLICY_HASH
        and plan.get('content_hash')==text_hash(revision['chapters'])
        and plan.get('requirements_hash')==requirements_hash(book))


def prepare_facts(old, chapters, plan):
    prior={c['number']:c for c in old['chapters']};current={c['number']:c for c in chapters}
    semantic=set(plan['semantic_chapters']);formatting=set(plan['formatting_chapters'])
    stale=set(plan['dependent_chapters'])|set(plan['unknown_context_chapters'])
    result=[];ambiguous=set()
    for original in old.get('facts',[]):
        n=original.get('chapter')
        if n in semantic:continue
        fact=deepcopy(original)
        if n in formatting:
            quote=fact.get('quote')
            span=locate_patch(current[n]['text'],quote,fact.get('paragraph')) if quote else None
            if span and fact.get('source_hash')==digest(prior[n]['text']):
                start,end=span
                fact.update(quote=current[n]['text'][start:end],source_hash=digest(current[n]['text']),
                    paragraph=sum(1 for m in re.finditer(r'[^\r\n]+',current[n]['text'])
                                  if m.start()<=start and m[0].strip()),
                    reanchored_from_hash=original['source_hash'])
            else:
                fact['context_stale']=True
                ambiguous.add(n)
        for dep in fact.get('dependencies',[]) if isinstance(fact.get('dependencies',[]),list) else []:
            if isinstance(dep,dict) and dep.get('chapter') in formatting:
                d=dep['chapter']
                if dep.get('hash')==digest(prior[d]['text']):dep['hash']=digest(current[d]['text'])
        if n in stale:
            fact.update(context_stale=True,context_stale_reason='前章内容变化后，旧语义提取未重新核验')
        result.append(fact)
    plan['ambiguous_fact_chapters']=sorted(ambiguous)
    plan['review_chapters']=sorted(set(plan['review_chapters'])|ambiguous)
    return result


def merge_pending(plan, book_before, old, jobs):
    merged=deepcopy(plan)
    model=set(plan['model_refresh_chapters']);local=set(plan['local_index_chapters'])
    review=set(plan['review_chapters']);inherited=set()
    owners=[(j,list(j.get('refresh_queue') or [])) for j in jobs]
    if book_before.get('memory_dirty'):
        dirty=book_before.get('memory_dirty_chapters')
        dirty=list(dirty) if isinstance(dirty,list) and dirty else [c['number'] for c in old['chapters']]
        owners.append((book_before,dirty))
    valid_numbers={c['number'] for c in old['chapters']}
    for owner,pending in owners:
        pending={n for n in pending if type(n) is int and n in valid_numbers}
        inherited |= pending
        previous=owner.get('author_edit_plan')
        if plan_valid(previous,book_before,old):
            local |= pending & set(previous.get('local_index_chapters',[]))
            model |= pending-set(previous.get('local_index_chapters',[]))
            review |= set(previous.get('review_chapters',[]))
        else:
            model |= pending  # Legacy or changed requirements: never silently shrink earlier work.
            review |= pending
    local -= model
    merged.update(model_refresh_chapters=sorted(model),local_index_chapters=sorted(local),
                  review_chapters=sorted(review),inherited_pending_chapters=sorted(inherited))
    return merged


def rebind_checks(job, book_before, old, book, new, plan):
    from .efficiency import basis
    cache=job.get('review_reuse',{}).get('pov',{})
    semantic=plan['semantic_chapters'];formatted=plan['formatting_chapters']
    rebound=[]
    for key,row in cache.items():
        if not str(key).isdecimal() or not isinstance(row,dict):continue
        n=int(key)
        if not any(c<=n for c in formatted) or any(c<=n for c in semantic):continue
        if row.get('basis')!=basis(job,book_before,old,n):continue
        check=row.get('check')
        if not isinstance(check,dict):continue
        subset=dict(new,chapters=[c for c in new['chapters'] if c['number']==n])
        valid=coverage_report(subset,dict(chapter_checks=[check]),[],require_segments=True,
            first_person=book['brief'].get('pov','第一人称') in {'第一人称','first_person'})
        if len(valid)==1 and valid[0]['pov']=='pass':
            row.update(basis=basis(job,book,new,n),format_rebound_from=old['id'])
            rebound.append(n)
    return sorted(rebound)


def schedule(store, db, book_before, old, book, new, plan, jobs):
    merged=merge_pending(plan,book_before,old,jobs)
    pending=sorted(set(merged['model_refresh_chapters'])|set(merged['local_index_chapters']))
    valid_numbers={c['number'] for c in new['chapters']}
    dirty={n for n in (book_before.get('memory_dirty_chapters') or []) if type(n) is int and n in valid_numbers}
    dirty |= set(pending)|set(plan.get('ambiguous_fact_chapters',[]))
    book['memory_dirty_chapters']=sorted(dirty)
    book['memory_dirty']=bool(dirty)
    book['author_edit_plan']=deepcopy(merged)
    for job in jobs:
        store.books.archive_writing(job,'作者编辑前文后，未完成片段保留，按影响范围重新承接')
        next_stage='approve' if job['stage']=='approve' else 'write' if len(new['chapters'])<book['brief']['chapter_count'] else 'review'
        rebound=rebind_checks(job,book_before,old,book,new,plan)
        job['author_edit_plan']=deepcopy(merged)
        job['author_edit_plan']['rebound_check_chapters']=rebound
        job['author_edit_refresh_stats']=dict(model_chapters=[],local_chapters=[])
        change(job,revision=new['id'],stage='extract' if pending else next_stage,
            refresh_queue=pending,refresh_after=next_stage,after_extract=next_stage,
            status='paused',control=None,partial=None,error=None)
        if pending:job['extract_chapter']=pending[0]
        else:job.pop('extract_chapter',None)
        store.put('jobs',job['id'],job,db)
        store.event(db,job['id'],'author_edit_scope',model_refresh=merged['model_refresh_chapters'],
            local_index=merged['local_index_chapters'],review=merged['review_chapters'],rebound_checks=rebound)
    store.put('books',book['id'],book,db)
    return merged
