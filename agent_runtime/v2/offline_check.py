"""Read-only, bounded manuscript checks. No gateway or model transport."""
from collections import Counter, defaultdict
from pathlib import Path
import re

from .departure import departure_conflicts
from .primitives import digest
from .quality import lines, repeated_passages
from .repetition import adjacent_copies, deliberate_repeat, sentence_units


RULE_HASH = digest([Path(__file__).read_text(encoding='utf-8')] + [
    (Path(__file__).parent/name).read_text(encoding='utf-8')
    for name in ('departure.py','repetition.py','quality.py')])
MAX_CHARS = 200000
MAX_FINDINGS = 100


def ref(chapter, start, end=None):
    ps = lines(chapter['text'])
    end = end or start
    return dict(chapter=chapter['number'], paragraph=start, paragraph_end=end,
                quote='\n'.join(ps[start-1:end]))


def retained_quote(quote, retained):
    return any(quote and quote in row.get('quote','') for row in retained)


def recurrence_allowed(chapter, start, end, instruction, retained):
    quote = ref(chapter, start, end)['quote']
    units = [u for u in sentence_units(chapter['text']) if start <= u['paragraph'] <= end]
    return (retained_quote(quote,retained) or deliberate_repeat(chapter['text'], quote, instruction)
            or bool(units and all(u['quoted'] for u in units)))


def repeated_blocks(chapters, instruction, retained):
    """Include short paragraphs in repeated blocks; similarity is not a verdict."""
    index = defaultdict(list)
    by_number = {c['number']:c for c in chapters}
    for c in chapters:
        ps = lines(c['text'])
        for start in range(len(ps)-1):
            for size in range(2, min(12, len(ps)-start)+1):
                block = tuple(ps[start:start+size])
                if len(re.sub(r'\W', '', ''.join(block))) >= 16:
                    index[block].append((c['number'], start+1, start+size))
    candidates = [(block,sites) for block,sites in index.items() if len(sites)>1]
    selected = []
    for block,sites in sorted(candidates, key=lambda r:-(len(r[0])*len(r[1]))):
        quote = '\n'.join(block)
        # Consolidate nested parts of the same copied ending into one finding.
        if any((quote in old_quote or old_quote in quote) and all(any(
                n == on and max(a,oa) <= min(b,ob) for on,oa,ob in old_sites)
                for n,a,b in sites) for old_quote,old_sites in selected):
            continue
        selected.append((quote,sites))
        allowed = all(recurrence_allowed(by_number[n],a,b,instruction,retained) for n,a,b in sites)
        yield dict(kind='repeated_block', disposition='protected' if allowed else 'review',
            reason='存在引用、回忆或明确保留线索，按有意复现保留核对。' if allowed else
                   '连续多段原文复用；请区分总结重复、正常呼应和同一事件重演。',
            evidence=[ref(by_number[n],a,b) for n,a,b in sites])


def continuity_hints(book, chapters):
    """Only grounded hints; metaphors and omitted transitions need human judgment."""
    goals = {c['number']:c.get('goal','') for c in (book.get('plan') or {}).get('chapters', [])}
    delay = r'(?:数|几|[一二三四五六七八九十两\d]+)(?:天|周|个月|年)后'
    excluded = re.compile(r'回忆|想起|记得|录像|视频|梦里|比喻|仿佛|好像')
    building = re.compile(r'(?:站|走|坐)(?:在|到|进|出)([\u4e00-\u9fff]{2,8}(?:大厦|办公楼|大楼))(?:的)?废墟')
    for c in chapters:
        ps = lines(c['text'])
        unquoted = {u['paragraph'] for u in sentence_units(c['text']) if not u['quoted']}
        planned = re.search(delay, goals.get(c['number'],''))
        if planned and not re.search(delay, '\n'.join(ps[:3])):
            for p,text in enumerate(ps[:12],1):
                if p in unquoted and not excluded.search(text) and re.search(r'刚才.{0,12}(?:还在|仍在)',text):
                    yield dict(kind='timeline_hint', disposition='review',
                        reason='大纲安排“'+planned[0]+'”，正文却用“刚才”回接前一场景；需核对时间承接。',
                        outline_quote=goals[c['number']], evidence=[ref(c,p)])
        for p,text in enumerate(ps,1):
            match = building.search(text)
            if not match or p not in unquoted or excluded.search(text):
                continue
            for q,later in enumerate(ps[p:],p+1):
                if (q in unquoted and match[1] in later and not excluded.search(later)
                        and re.search(r'摇摇欲坠|仍然?矗立|仍然?立|完好',later)):
                    yield dict(kind='scene_state_hint', disposition='review',
                        reason='同一建筑先写为废墟，后又写为仍站立或摇摇欲坠；需区分实体场景与商业崩溃的比喻。',
                        evidence=[ref(c,p),ref(c,q)])
                    break


def check_manuscript(book, revision):
    chapters = sorted(revision['chapters'], key=lambda c:c['number'])
    if not chapters or not any(c['text'].strip() for c in chapters):
        raise ValueError('尚无可检查的正文')
    if sum(len(c['text']) for c in chapters) > MAX_CHARS:
        raise ValueError('免费全文检查支持20万字符以内的稿件，当前稿件超出检查范围')
    instruction = '\n'.join(str(book.get('brief',{}).get(k,'')) for k in ('constraints','author_notes'))
    retained = book.get('retained_issues',[])
    by_number = {c['number']:c for c in chapters}
    findings = []
    for c in chapters:
        for copy in adjacent_copies(c['text'],instruction):
            evidence = [dict(ref(c,o['paragraph']), action_quote=copy['quote'],
                             start_offset=o['start'], end_offset=o['end']) for o in copy['occurrences']]
            protected = retained_quote(copy['quote'],retained)
            findings.append(dict(kind='adjacent_copy',disposition='protected' if protected else 'confirmed',
                reason='作者已明确保留这段复现，不作为确定问题。' if protected else
                       '相邻叙述句原样复制，未发现对白或明确复现线索。',evidence=evidence))
    for row in departure_conflicts(chapters):
        findings.append(dict(kind='departure_order',disposition='confirmed',reason=row['reason'],
            evidence=[row[k] for k in ('boarding','departure','approach')]))
    findings.extend(repeated_blocks(chapters,instruction,retained))
    for row in repeated_passages(revision,instruction):
        if row.get('match')=='adjacent_exact':
            continue
        refs = [row['related_evidence'][0], *row['occurrences']]
        if any(all(any(e['chapter']==s['chapter'] and e['paragraph']<=s['paragraph']<=e.get('paragraph_end',e['paragraph'])
                      for e in f['evidence']) for s in refs) for f in findings):
            continue
        protected = all(retained_quote(e['quote'],retained) for e in refs)
        findings.append(dict(kind='similar_passage',disposition='protected' if protected else 'review',
            reason='作者已保留该段复现。' if protected else '原文段落相同或高度相似，需作者判断是否应保留。',
            evidence=[ref(by_number[e['chapter']],e['paragraph']) for e in refs]))
    findings.extend(continuity_hints(book,chapters))
    priority = {'confirmed':0,'review':1,'protected':2}
    findings.sort(key=lambda f:(priority[f['disposition']],f['evidence'][0]['chapter'],f['evidence'][0]['paragraph']))
    for f in findings:
        f['id'] = digest(f)
    counts = Counter(f['disposition'] for f in findings)
    return dict(schema_version=1,rule_hash=RULE_HASH,book_id=book['id'],book_version=book['version'],
        revision=revision['id'],content_hash=digest(chapters),model_calls=0,read_only=True,
        checked_chapters=[c['number'] for c in chapters],
        counts={k:counts[k] for k in priority},findings=findings[:MAX_FINDINGS],
        total_findings=len(findings),truncated=len(findings)>MAX_FINDINGS,
        boundary='免费检查只覆盖列出的程序模式；待判断线索不授予自动改稿权限，未命中不代表整稿验收通过。')
