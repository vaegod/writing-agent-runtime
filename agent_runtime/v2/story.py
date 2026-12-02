"""Versioned, evidence-bound story memory and scene assignments."""
import math
from .primitives import digest


def cast(plan):
    result = []
    items=plan.get('characters', [])
    if isinstance(items,str): items=[items]
    if not isinstance(items,list): items=[]
    for item in items:
        if isinstance(item, str):
            # Free text from the editor is kept verbatim; do not invent names.
            result.append(dict(id='person_'+digest(item)[:16], description=item))
        elif isinstance(item, dict) and isinstance(item.get('name'), str):
            name = item['name'].strip()
            result.append({**item, 'id':'person_'+digest(name)[:16]})
    return result


def narrator_name(brief,plan=None):
    selected=brief.get("narrator_name","")
    planned=(plan or {}).get("narrator_name","")
    return planned if selected in {"","主角","我","原稿中的我"} and planned else selected or planned


def perspective(brief, plan=None):
    """One author-owned POV contract for writing, editing and review."""
    pov = brief.get('pov') or '第一人称'
    if pov in {'第一人称', 'first_person'}:
        narrator = narrator_name(brief,plan) or '原稿中的我'
        return f'使用第一人称；我指{narrator}。只写我的亲见、亲闻、明确回忆或推测；不能直接描写我无法获知的他人内心，不得凭空增加转述或证人来圆视角。'
    return f'使用作者指定的{pov}，遵守该视角的知情范围和焦点人物；不得擅自切换为第一人称或其他叙述视角。'


def allocate(total, weights):
    weights = [w if isinstance(w, (int,float)) and math.isfinite(w) and w > 0 else 1 for w in weights]
    if not weights:
        return []
    raw = [total*w/sum(weights) for w in weights]
    values = [int(v) for v in raw]
    for i in sorted(range(len(values)),key=lambda i:raw[i]-values[i],reverse=True)[:total-sum(values)]:
        values[i] += 1
    return values


def _compile_beats(scene, scene_id, total):
    """Compile a model scene into small, ordered state-changing beats.

    Older plans only contain one scene event.  They remain valid: the compiler
    creates one conservative beat instead of inventing extra plot.  New plans
    may provide 1–4 beats with explicit actions and changes; their character
    budgets are allocated deterministically from the scene budget.
    """
    raw = scene.get('beats') if isinstance(scene, dict) else None
    if not isinstance(raw, list) or not raw:
        raw = [dict(action=scene.get('event', ''),
                    change=scene.get('new_information') or scene.get('after', ''),
                    consequence=scene.get('after', ''),
                    preserve=scene.get('preserve', ''), weight=1)]
    beats = []
    for index, item in enumerate(raw[:4]):
        if isinstance(item, str):
            item = dict(action=item)
        if not isinstance(item, dict):
            continue
        action = str(item.get('action') or item.get('event') or scene.get('event', '')).strip()
        change = str(item.get('change') or item.get('new_information') or item.get('after') or '').strip()
        consequence = str(item.get('consequence') or item.get('after') or '').strip()
        if not action:
            continue
        beats.append(dict(
            id=f'{scene_id}-beat-{index + 1}', order=index + 1,
            action=action, change=change, consequence=consequence,
            preserve=str(item.get('preserve') or scene.get('preserve') or '').strip(),
            weight=item.get('weight', 1) if isinstance(item.get('weight', 1), (int, float)) else 1,
        ))
    if not beats:
        beats=[dict(id=f'{scene_id}-beat-1', order=1,
                    action=str(scene.get('event', '推进当前场景')),
                    change=str(scene.get('new_information') or scene.get('after') or ''),
                    consequence=str(scene.get('after') or ''),
                    preserve=str(scene.get('preserve') or ''), weight=1)]
    for beat, size in zip(beats, allocate(total, [b['weight'] for b in beats])):
        beat['target_chars'] = size
    return beats


def scenes(chapter):
    source = chapter.get('scene_tasks') or chapter.get('scenes') or [chapter['goal']]
    if not isinstance(source,list):
        source = [chapter['goal']]
    result=[]
    for i, value in enumerate(source):
        raw_item = dict(value) if isinstance(value,dict) else dict(event=str(value))
        raw_beats = raw_item.get('beats')
        item = raw_item
        item = {k:v for k,v in item.items() if k in {'event','before','after','new_information','preserve','weight','location','information_source','source_evidence','narrator_present'} and isinstance(v,(str,int,float))}
        item.setdefault('event', chapter['goal'])
        item.update(id=f"chapter-{chapter['number']}-scene-{i+1}", order=i+1)
        if isinstance(raw_beats, list):
            item['beats'] = raw_beats
        result.append(item)
    for item, size in zip(result, allocate(chapter['target_chars'], [s.get('weight',1) for s in result])):
        item['target_chars']=size
        item['beats'] = _compile_beats(item, item['id'], size)
    return result


def valid_fact(fact, chapters):
    if fact.get('status') in {'rejected','stale'} or fact.get('context_stale'):
        return False
    sources = {c['number']:c for c in chapters}
    c = sources.get(fact.get('chapter'))
    if not c or fact.get('source_hash') != digest(c['text']):
        return False
    dependencies=fact.get('dependencies', [])
    if not isinstance(dependencies,list):return False
    for dep in dependencies:
        if not isinstance(dep,dict) or dep.get('chapter') not in sources or dep.get('hash') != digest(sources[dep['chapter']]['text']):
            return False
    return True


def memory(revision, plan, chapter=None):
    chapters=revision.get('chapters', [])
    effective=[f for f in revision.get('facts',[]) if valid_fact(f,chapters)]
    if chapter is not None:
        effective=[f for f in effective if f['chapter'] < chapter]
    groups={k:[] for k in ('event','knowledge','relationship','item','foreshadowing','character_speech','source_excerpt')}
    for fact in effective:
        kind='character_speech' if fact.get('status')=='character_speech' or fact.get('event_mode')=='claim' and fact.get('status')!='author_confirmed' else fact.get('kind','source_excerpt')
        groups.setdefault(kind,[]).append(fact)
    return dict(characters=cast(plan), narrator=plan.get('narrator_name',''), **groups,
                excluded=len(revision.get('facts',[]))-len(effective),
                note='所有模型抽取均待核实；人物说法和后续计划不等于已发生事实。')


def fact_fields(fact, chapter, revision, plan, brief=None):
    """Retain only typed extraction fields and known dependencies, never supplied trust flags."""
    result={k:fact[k] for k in ('kind','content','quote','subject','action','object','time','before','after','learned_via','scene_id','event_mode','temporal_scope') if isinstance(fact.get(k),str)}
    from .story_graph import normalize_relations, normalize_changes
    relations=normalize_relations(fact.get("relations"))
    changes=normalize_changes(fact.get("state_changes"))
    if relations:result["relations"]=relations
    if changes:result["state_changes"]=changes
    source_narrator=narrator_name(brief or {},plan)
    if source_narrator:
        result["source_narrator"]=source_narrator
        for row in relations:
            for key in ("subject","object"):
                if row[key]=="我":row[key]=source_narrator
        for row in changes:
            for key in ("entity","value"):
                if row[key]=="我":row[key]=source_narrator
    if result.get("temporal_scope") not in {"current","past","future","unknown"}:
        result["temporal_scope"]="unknown"
    if result.get('event_mode') not in {'occurrence','recall','claim','uncertain'}:
        result['event_mode']='uncertain'
    result['kind']=result.get('kind') if result.get('kind') in {'event','knowledge','relationship','item','foreshadowing','character_speech'} else 'source_excerpt'
    chapter_plan=next((c for c in plan.get('chapters',[]) if c.get('number')==chapter),None)
    if not chapter_plan or result.get('scene_id') not in {s['id'] for s in scenes(chapter_plan)}:
        result.pop('scene_id',None)
    result['id']='fact_'+digest([chapter,result.get('kind'),result.get('quote'),result.get('content'),
                               result.get("relations"),result.get("state_changes")])[:20]
    people={p.get('name'):p['id'] for p in cast(plan) if p.get('name')}
    result['entity_ids']=[people[n] for n in (fact.get('entities') if isinstance(fact.get('entities'),list) else []) if isinstance(n,str) and n in people]
    by_number={c['number']:c for c in revision['chapters']}
    deps=fact.get('depends_on',[])
    result['dependencies']=[dict(chapter=n,hash=digest(by_number[n]['text'])) for n in sorted(set(n for n in deps if type(n) is int and n<chapter and n in by_number))] if isinstance(deps,list) else []
    return result


def impact(previous, chapters):
    if not previous:
        return []
    old={c['number']:c for c in previous['chapters']}
    changed=[c['number'] for c in chapters if c['number'] in old and c['text']!=old[c['number']]['text']]
    pending={r['chapter']:dict(r) for r in previous.get('impacts',[]) if any(c['number']==r['chapter'] for c in chapters)}
    for c in chapters:
        prior=[n for n in changed if n<c['number']]
        if prior:
            original=pending.get(c['number'],{})
            pending[c['number']]=dict(chapter=c['number'], changed_chapters=sorted(set(prior+original.get('changed_chapters',[]))),
                                      status='needs_review',reason='前章正文已修改；需核对知情范围、事件后果和承接，不自动改写本章。')
    return list(pending.values())
