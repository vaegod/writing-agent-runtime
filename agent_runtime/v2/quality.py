"""Evidence-bound quality checks. Similarity is a lead, never a deletion order."""
import re
from difflib import SequenceMatcher

from .primitives import digest
from .repetition import adjacent_copies, deliberate_repeat

SOURCE_MARKERS={
    'direct':r'我(?:们)?(?:却|也|仍|正(?:在)?|已经|刚|就|先|再次|再|这时|此时)?(?:看|听|在|走|站|推|拿|坐|望|接|把|问|说|点|收到|读|递|发现|付|回|收|打开|转|握|捏|带|跟|陪|交|见|到|进入|等|放|离开|拖|抬|低头|摇|眯|停|下(?:车|了车)|约好)',
    'reported':r'告诉|说|听|电话|转述|信|录音|读|新闻|报道',
    'remembered':r'回忆|想起|记得|那年|当时|前世|从前|以前|曾经|过去',
    'inferred':r'我猜|我推测|我想|我以为|我担心|也许|可能'}


def source_candidates(revision):
    from .control import source_cues
    return [dict(chapter=c['number'],paragraph_count=len(lines(c['text'])),
        candidates={kind:[i+1 for i,p in enumerate(lines(c['text']))
            if re.search(pattern,source_cues(p))] for kind,pattern in SOURCE_MARKERS.items()})
        for c in revision['chapters']]


def source_choices(revision):
    """Version-local, typed references to actual source hints, not pass labels."""
    return {f"{row['chapter']}:{kind}:{p}":dict(chapter=row['chapter'],source=kind,paragraph=p,
        quote=lines(next(c['text'] for c in revision['chapters'] if c['number']==row['chapter']))[p-1])
        for row in source_candidates(revision) for kind,positions in row['candidates'].items() for p in positions}


def bind_current_issues(issues, revision):
    """A current quote cannot inherit the end position of a historical quote."""
    output=[]
    for old in issues:
        row=dict(old)
        span=evidence_span(revision,row.get('chapter'),row.get('quote'),row.get('paragraph'))
        if not span:
            span=evidence_span(revision,row.get('chapter'),row.get('quote'))
        if span:
            row.update(quote=span['quote'],paragraph=span['start'],paragraph_end=span['end'],quote_paragraph=span['start'])
        output.append(row)
    return output


def add_patch_span(spans, span, after):
    """Identical edits and overlapping deletions commute; other overlaps fail."""
    overlapping=[r for r in spans if span[0]<r[1] and r[0]<span[1]]
    if not overlapping:
        spans.append((*span,after));return True
    if all(r==(span[0],span[1],after) for r in overlapping):
        return True
    if after=='' and all(r[2]=='' for r in overlapping):
        merged=(min([span[0]]+[r[0] for r in overlapping]),max([span[1]]+[r[1] for r in overlapping]),'')
        spans[:]=[r for r in spans if r not in overlapping]+[merged]
        return True
    return False


def locate_before(text, before):
    if text.count(before)==1:
        return before
    table=str.maketrans({'“':'"','”':'"','‘':"'",'’':"'",'：':':'})
    normalized=text.translate(table)
    needle=before.translate(table)
    if needle and normalized.count(needle)==1:
        start=normalized.index(needle)
        return text[start:start+len(before)]
    positions=[i for i,c in enumerate(normalized) if not c.isspace()]
    compact=''.join(normalized[i] for i in positions)
    needle=''.join(needle.split())
    if needle and compact.count(needle)==1:
        start=compact.index(needle)
        return text[positions[start]:positions[start+len(needle)-1]+1]
    return None


def normalize_issue(raw):
    """Resolve mixed labels into one supported type; preserve reported labels."""
    row = dict(raw)
    value=row.get('defect_type','')
    kinds = set(re.split(r'[/／、|]', value if isinstance(value,str) else ''))
    categories = {'pov_leak':'视角', 'identity_name':'称谓',
                  'replayed_event':'重复', 'contradiction':'因果', 'preference':'语言'}
    selected = next((k for k in categories if k in kinds), None)
    if selected:
        row.update(reported_category=row.get('category'), reported_defect_type=row.get('defect_type'),
                   category=categories[selected], defect_type=selected)
    return row


def locate_patch(text, before, paragraph=None, paragraph_end=None):
    """Return offsets, using an explicit paragraph only to disambiguate exact text."""
    if paragraph is None:
        found = locate_before(text, before)
        return (text.index(found), text.index(found)+len(found)) if found else None
    blocks = []
    offset = 0
    for line in text.splitlines(keepends=True):
        if line.strip():
            left = len(line)-len(line.lstrip())
            blocks.append((offset+left, offset+len(line.rstrip())))
        offset += len(line)
    end = paragraph if paragraph_end is None else paragraph_end
    if type(paragraph) is not int or type(end) is not int or not 1 <= paragraph <= end <= len(blocks):
        return None
    start, stop = blocks[paragraph-1][0], blocks[end-1][1]
    found = locate_before(text[start:stop], before)
    if not found:
        # A valid but off-by-one model range must not discard a uniquely
        # anchored literal patch. Repeated text still requires exact positions.
        found=locate_before(text,before)
        return (text.index(found),text.index(found)+len(found)) if found else None
    begin = start + text[start:stop].index(found)
    return begin, begin+len(found)


def shortened_names(issues, book, instruction=''):
    from .primitives import encode
    author_context=encode(book.get('plan'))+encode(book['brief'])+instruction
    mapping={}
    for issue in issues:
        if issue.get('category')!='称谓' or issue.get('status')!='confirmed' or issue.get('protected'):
            continue
        match=re.fullmatch(r'将[“\"\']?([\u4e00-\u9fff]{2})[”\"\']?改为[“\"\']?([\u4e00-\u9fff]{3})[”\"\']?',issue.get('suggestion','').strip())
        if not match:continue
        old,new=match.groups()
        if old==new[0]+new[-1] and new in author_context and old not in author_context and old in issue.get('quote','') and any(new in e.get('quote','') for e in issue.get('related_evidence',[])):
            mapping[old]=new
    return mapping


def requested_name_restorations(book, instruction):
    from .primitives import encode
    author_context=encode(book.get('plan'))+encode(book['brief'])
    mapping={}
    for clause in re.split(r'[。；;]',instruction):
        if re.search(r'不(?:要|想|能|可|允许|需要)',clause):continue
        match=re.search(r'(?:所有|全部)([\u4e00-\u9fff]{2})(?:恢复为|统一为|改为|改成).{0,24}?([\u4e00-\u9fff]{3})(?=[，,\s]|$)',clause)
        if match:
            old,new=match.groups()
            if old==new[0]+new[-1] and new in author_context:mapping[old]=new
    return mapping


def lines(text):
    return [p.strip() for p in text.splitlines() if p.strip()]


def repeated_passages(revision, instruction='', *, exact_only=False):
    entries = [(c['number'], i + 1, p, re.sub(r'\W', '', p))
               for c in revision['chapters'] for i, p in enumerate(lines(c['text']))
               if len(re.sub(r'\W', '', p)) >= 24]
    result = []
    groups = {}
    sources={c['number']:c['text'] for c in revision['chapters']}
    for c in revision['chapters']:
        for copy in adjacent_copies(c['text'], instruction):
            occurrences=[dict(chapter=c['number'],paragraph=o['paragraph'],quote=copy['quote'])
                for o in copy['occurrences']]
            raw=dict(chapter=c['number'],paragraph=copy['paragraph'],quote=copy['quote'],category='重复',
                defect_type='replayed_event',match='adjacent_exact',related_evidence=occurrences[:1],
                reason='相邻位置存在原样叙述；核对是否为有意复现，不自动删除。',suggestion='按章号、段号核对重复发生位置。')
            result.append(dict(raw,id=digest(raw),revision=revision['id'],status='pending',origin='similarity',
                occurrences=occurrences[1:]))
    for index, (chapter, paragraph, quote, normalized) in enumerate(entries):
        if deliberate_repeat(sources[chapter],quote,instruction):
            continue
        for old_chapter, old_paragraph, old_quote, previous in entries[:index]:
            if min(len(normalized), len(previous)) / max(len(normalized), len(previous)) < .85:
                continue
            exact = normalized == previous
            if not exact:
                if exact_only:
                    continue
                # Cheap character overlap avoids expensive alignment for unrelated paragraphs.
                a, b = set(normalized), set(previous)
                if len(a & b) / max(1, len(a | b)) < .75:
                    continue
                if SequenceMatcher(None, previous, normalized, autojunk=False).ratio() < .9:
                    continue
            evidence = dict(chapter=old_chapter, paragraph=old_paragraph, quote=old_quote)
            if any(r['chapter']==chapter and r['quote']==quote and
                   any(o['paragraph']==paragraph for o in r.get('occurrences',[])) for r in result):
                break
            key=(chapter, old_chapter, previous)
            if key in groups:
                groups[key]['occurrences'].append(dict(chapter=chapter,paragraph=paragraph,quote=quote))
                break
            raw = dict(chapter=chapter, paragraph=paragraph, quote=quote, category='重复',
                       reason=f'与第{old_chapter}章第{old_paragraph}段文字高度相似；需区分重复剧情、回忆、引用和有意复现。',
                       suggestion='核对两处事件是否新增信息或后果；不要仅凭相似度删除。',
                       related_evidence=[evidence], match='exact' if exact else 'near')
            result.append(dict(raw, id=digest(raw), revision=revision['id'],
                               status='pending', origin='similarity',
                               occurrences=[dict(chapter=chapter,paragraph=paragraph,quote=quote)]))
            groups[key]=result[-1]
            break  # one earlier source per passage; no quadratic output
    return result


def evidence_span(revision, chapter, quote, paragraph=None, paragraph_end=None):
    if type(chapter) is not int or not isinstance(quote, str) or not quote:
        return None
    for c in revision['chapters']:
        if c['number'] == chapter:
            source='\n'.join(lines(c['text']))
            if type(paragraph) is int and paragraph_end is None:
                paragraph_end=paragraph+len(lines(quote))-1
            position=locate_patch(source,quote,paragraph,paragraph_end)
            if not position:return None
            start,end=position
            canonical=source[start:end]
            return dict(start=source[:start].count('\n')+1,end=source[:end].count('\n')+1,quote=canonical)
    return None


def anchored_quote(revision, chapter, quote, paragraph=None):
    span=evidence_span(revision,chapter,quote,paragraph)
    return span['start'] if span else None


def canonical_review(revision,data):
    """Resolve stable references; never manufacture a missing/paraphrased quote."""
    result=dict(data)
    choices=source_choices(revision)
    for key in ('issues','chapter_checks','dependency_checks','verifications'):
        rows=[]
        for raw in data.get(key,[]) if isinstance(data.get(key),list) else []:
            if not isinstance(raw,dict):continue
            row=dict(raw);chapter=next((c for c in revision['chapters'] if c['number']==row.get('chapter')),None)
            if key=='verifications' and row.get('chapter')==0 and row.get('field') in {'title','lead'}:
                row.update(quote=revision.get(row['field'],''),paragraph=0)
            reference=row.get('quote_paragraph',row.get('paragraph'))
            supplied=evidence_span(revision,row.get('chapter'),row.get('quote'),reference)
            stable_reference=row.get('quote_paragraph')
            if not supplied and chapter and type(stable_reference) is int and 1<=stable_reference<=len(lines(chapter['text'])):
                row.update(reported_quote=row.get('quote',''),quote=lines(chapter['text'])[stable_reference-1],paragraph=stable_reference)
            span=evidence_span(revision,row.get('chapter'),row.get('quote'),reference)
            if span:row.update(quote=span['quote'],paragraph=span['start'],paragraph_end=span['end'])
            if key=='chapter_checks' and isinstance(row.get('segments'),list):
                segments=[]
                for old in row['segments']:
                    segment=dict(old) if isinstance(old,dict) else old
                    if isinstance(segment,dict) and 'source_key' in segment:
                        choice=choices.get(segment['source_key']) if isinstance(segment['source_key'],str) else None
                        if choice and choice['chapter']==row.get('chapter') and choice['source']==segment.get('source'):
                            segment['source_paragraph']=choice['paragraph']
                            segment['source_quote']=choice['quote']
                        else:
                            segment['source_paragraph']=None
                    segments.append(segment)
                row['segments']=segments
            if key=='issues':row.pop('grounded_pov',None)
            rows.append(row)
        if key in data:result[key]=rows
    return result


def grounded_pov(issue,revision,book):
    """Strict textual evidence for a leak, independent of plan predictions."""
    if issue.get('defect_type')!='pov_leak' or book['brief'].get('pov','第一人称') not in {'第一人称','first_person'}:return False
    from .story import narrator_name
    from .control import source_cues
    current=re.sub(r'“[^”]*”|「[^」]*」|"[^\"]*"','',source_cues(issue.get('quote','')))
    if re.search(r'告诉我|对我说|我读|信中|日记|录音|电视|报道|我猜|我推测',current):return False
    name=narrator_name(book['brief'],book['plan'])
    if name and name not in {'我','主角','原稿中的我','叙述者'} and re.search(r'(?:^|[。！？；，\n])\s*'+re.escape(name)+r'(?:正(?:在)?|也|已经)?(?:坐|站|走|看|停|说|觉得|低头|抬头|握|拿|推|笑)',current):
        return True
    memory=re.search(r'(?P<subject>他|她|[\u4e00-\u9fff]{2,4})(?:想起|回忆起|心里(?:暗自)?(?:想|决定)|心想|内心认定)',current)
    return bool(memory and not memory.group('subject').endswith('我'))


def segment_diagnostics(chapter_lines, start, end, source, source_paragraph):
    """Literal cues cannot certify an earlier remote scene or private memory."""
    from .control import source_cues
    problems = []
    for p in range(start, end+1):
        text = source_cues(chapter_lines[p-1])
        private_memory=re.search(r'(?:他|她|[\u4e00-\u9fff]{2,4})(?:想起|回忆起|心里(?:暗自)?(?:想|决定)|心想|内心认定)',text)
        explicit=re.search(r'告诉我|对我说|我读|信中|日记|录音|采访|报道|我猜|我推测|我以为',text)
        reported_memory=(source=='reported' and re.search(r'告诉我|对我说|采访|信中|日记|录音',source_cues(chapter_lines[source_paragraph-1])))
        if private_memory and not explicit and (source in {'direct','remembered'} or source=='reported' and not reported_memory):
            problems.append(dict(kind='source_scope', paragraph=p, reason='亲历或自身回忆不能单独证明他人私人记忆和内心'))
        if start < p <= source_paragraph and re.search(r'与此同时|城市另一端|另一边|另一处', text):
            problems.append(dict(kind='scene_boundary', paragraph=p, reason='来源位于场景转换之后，不能覆盖之前另一地点的场景'))
    return problems


def pov_patch_guard(before, after, narrator='', source_baseline=None):
    """Conservative regression checks; do not rewrite or invent the missing source."""
    from .control import source_cues
    failures=[]
    baseline=source_cues(before if source_baseline is None else source_baseline)
    current=source_cues(after)
    for tag,a,b,c,d in SequenceMatcher(None,lines(baseline),lines(current),autojunk=False).get_opcodes():
        if tag not in {'replace','insert'}:continue
        prior='\n'.join(lines(baseline)[a:b]);changed='\n'.join(lines(current)[c:d])
        if len(re.findall(r'新闻|报道',changed))>len(re.findall(r'新闻|报道',prior)):
            failures.append('视角修订在新的段落引入新闻或报道，原有其他场景的新闻不能证明新增的私下细节')
    for pattern in (r'听说|据说|有人告诉我|邻居告诉我|后来.{0,12}告诉我',
                    r'(?:新闻|报道).{0,16}(?:传出|获知|得知)|(?:通过|看到|从).{0,12}(?:报道|新闻)'):
        if len(re.findall(pattern,current))>len(re.findall(pattern,baseline)):
            failures.append('视角修订新增原稿没有的信息来源，不能用听说、报道或新转述证明私下细节')
    if narrator and narrator not in {'我','主角','原稿中的我','叙述者'}:
        old,new=lines(before),lines(after)
        for tag,a,b,c,d in SequenceMatcher(None,old,new,autojunk=False).get_opcodes():
            if tag!='replace':continue
            prior='\n'.join(old[a:b]);changed='\n'.join(new[c:d])
            if narrator not in prior or narrator in changed or changed.count('我')<=prior.count('我'):
                continue
            context='\n'.join(new[c:min(len(new),d+1)])
            if re.search(r'(?:在|属于|揉了揉|摸了摸|握住|拍了拍)(?:她|他)(?:的|身后|身旁|头发|肩膀|手)',source_cues(context)):
                failures.append('主角改成我后，相邻段落仍有可能指向主角的第三人称，必须核对并统一整段指代')
    return list(dict.fromkeys(failures))


def pov_regressions(revision, initial, book):
    """Keep earlier saved bad patches actionable after restart or later rounds."""
    from .story import narrator_name
    name=narrator_name(book['brief'],book['plan'])
    source={c['number']:c['text'] for c in initial['chapters']}
    issues=[]
    for chapter in revision['chapters']:
        before=source.get(chapter['number'],chapter['text'])
        if before==chapter['text']:continue
        failures=pov_patch_guard(before,chapter['text'],name,before)
        if not failures:continue
        candidates=[(n,p) for n,p in enumerate(lines(chapter['text']),1) if p not in lines(before)]
        located=next(((n,p) for n,p in candidates if anchored_quote(revision,chapter['number'],p)==n),None)
        if not located:continue
        n,quote=located
        row=dict(chapter=chapter['number'],paragraph=n,quote=quote,category='视角',defect_type='pov_leak',
            status='confirmed',origin='machine',reason='；'.join(failures),protected=False,scope='paragraph',
            suggestion='删除本任务新增且初稿没有的信息来源及无法获知的细节；用原稿已有来源支持必要事件；统一主角和相邻段落的指代，不把其他人物的她改成我。')
        issues.append(dict(row,id=digest(row),revision=revision['id']))
    return issues


def coverage_report(revision, data, issues, require_segments=False, first_person=True):
    data=canonical_review(revision,data)
    rows = data.get('chapter_checks', [])
    rows = rows if isinstance(rows, list) else []
    output = []
    for c in revision['chapters']:
        diagnostics=[]
        matches = [r for r in rows if isinstance(r, dict) and type(r.get('chapter')) is int and r['chapter'] == c['number']]
        row = matches[0] if len(matches) == 1 else {}
        status = row.get('pov')
        evidence = anchored_quote(revision, c['number'], row.get('quote'))
        if status not in {'pass', 'issue', 'uncertain'} or not evidence:
            status = 'unchecked'
        if status=='pass' and require_segments:
            covered=set()
            segments=row.get('segments',[])
            good=isinstance(segments,list) and bool(segments)
            chapter_lines = lines(c['text'])
            def reference(segment, key, quote_key):
                number = segment.get(key)
                if type(number) is int and 1 <= number <= len(chapter_lines):
                    return number, chapter_lines[number - 1]
                if key in segment:
                    return None, ''
                quote = segment.get(quote_key, segment.get('quote', ''))
                return anchored_quote(revision, c['number'], quote), quote
            for segment in segments if isinstance(segments,list) else []:
                if not isinstance(segment,dict):good=False;break
                start,end,source=segment.get('start'),segment.get('end'),segment.get('source')
                if type(start) is not int or type(end) is not int or not 1<=start<=end<=len(lines(c['text'])):
                    good=False;break
                span=set(range(start,end+1))
                evidence_paragraph, _ = reference(segment, 'quote_paragraph', 'quote')
                if covered & span or source not in {'direct','reported','remembered','inferred'} or evidence_paragraph not in span:
                    good=False;break
                source_paragraph, source_quote = reference(segment, 'source_paragraph', 'source_quote')
                from .control import source_cues
                if not source_paragraph or source_paragraph>end or (
                        first_person and not re.search(SOURCE_MARKERS[source],source_cues(source_quote))):
                    diagnostics.append(dict(kind='source_reference',source=source,
                        reported=segment.get('source_paragraph'),
                        reason='该来源编号未指向正文中已有的对应来源提示，不能默认使用第1段'))
                    good=False;break
                covered.update(span)
                if first_person:
                    risks=segment_diagnostics(chapter_lines,start,end,source,source_paragraph)
                    if risks:
                        diagnostics.extend(risks);good=False;break
            if not good or covered!=set(range(1,len(lines(c['text']))+1)):
                if not diagnostics:diagnostics.append(dict(kind='coverage',reason='范围、来源或段落覆盖不完整'))
                status='unchecked'
        if status == 'issue' and not any(i.get('chapter') == c['number'] and '视角' in i.get('category', '') and i.get('status') != 'invalid' for i in issues):
            status = 'uncertain'
        output.append(dict(chapter=c['number'], pov=status, quote=row.get('quote', '') if evidence else '',
                           reason=row.get('reason', '') if isinstance(row.get('reason'), str) else '',
                           **({'diagnostics':diagnostics} if diagnostics else {}),
                           revision=revision['id']))
    return output


def self_disavowed(issue):
    """An explicit no-defect conclusion in issues is not permission to rewrite."""
    reason = issue.get('reason', '')
    return (isinstance(reason, str) and bool(re.search(r'无矛盾|没有矛盾|计算正确|无实际错误|没有实际问题', reason))
            and not re.search(r'但是|但|然而|不过|却|仍然|仍有|另有', reason))


def advisory_issue(issue):
    """Only explicit preferences are dismissible; missing evidence is uncertainty."""
    if issue.get('origin') != 'model':
        return False
    if issue.get('defect_type') == 'preference':
        return True
    if issue.get('category') != '重复':
        return False
    return bool(re.search(r'丰富动作|动作(?:变化|层次)|调整台词|情绪递进|呼喊场景|同一情绪动作|缺乏.{0,8}(?:递进|新意)|排比句|金句|总结句|口号式|模板化结尾|句式重复|修辞堆叠|语言模板',
                          issue.get('reason', '')) or
                re.fullmatch(r'(?:我)?(?:甚至)?(?:没有|没|不)(?:回头|侧目|停顿)[。！]?',
                             issue.get('quote', '')))


def verification_report(revision, targets, data):
    rows = data.get('verifications', [])
    rows = rows if isinstance(rows, list) else []
    output = []
    for target in targets:
        matches = [r for r in rows if isinstance(r, dict) and r.get('issue_id') == target['id']]
        row = matches[0] if len(matches) == 1 else {}
        chapter = target['chapter']
        if chapter==0 and target.get('target') in {'title','lead'}:
            field=target['target'];value=revision.get(field,'');quote=row.get('quote','')
            valid=isinstance(quote,str) and bool(quote) and quote in value and row.get('field',field)==field
            status=row.get('status') if valid and row.get('status') in {'resolved','unresolved'} else 'uncertain'
            if digest(value)==target.get('before_hash'):status='unresolved'
            if status=='resolved' and (row.get('preserved') is not True or row.get('no_regression') is not True):status='uncertain'
            output.append(dict(issue_id=target['id'],chapter=0,category=target.get('category'),status=status,
                quote=quote if valid else '',paragraph=0 if valid else None,reason=row.get('reason') or '标题导语尚未取得当前核验依据',
                source_revision=target.get('revision'),revision=revision['id']))
            continue
        current = next((c for c in revision['chapters'] if c['number'] == chapter), None)
        status = 'uncertain'
        quote = row.get('quote', '')
        canonical=evidence_span(revision,chapter,quote)
        if canonical:quote=canonical['quote']
        paragraph = anchored_quote(revision, chapter, quote)
        advisory=advisory_issue(target)
        if advisory:
            status='dismissed'
            if not paragraph and current:quote=lines(current['text'])[0];paragraph=1
        elif paragraph and row.get('status')=='dismissed' and target.get('origin')=='model':
            # A false allegation needs no artificial prose edit. Its explicit,
            # current evidence and preservation checks are still mandatory.
            status='dismissed' if row.get('preserved') is True and row.get('no_regression') is True else 'uncertain'
        elif current and digest(current['text']) == target.get('before_hash'):
            status = 'unresolved'
        elif paragraph and row.get('status') in {'resolved', 'unresolved'}:
            status = row['status']
            if status == 'resolved' and (row.get('preserved') is not True or row.get('no_regression') is not True):
                status = 'uncertain'
        if current and target.get('category')=='篇幅' and type(target.get('repair_target_chars')) is int:
            from .control import chars
            actual=chars(current['text']);goal=target['repair_target_chars']
            if abs(actual-goal)>max(1,goal*target.get('length_tolerance',.1)):
                status='unresolved'
                if not paragraph:
                    quote=lines(current['text'])[0];paragraph=1
        if not advisory and current and target.get('category')=='重复' and target.get('quote') and current['text'].count(target['quote'])>=3:
            status='unresolved';quote=target['quote'];paragraph=next((i+1 for i,p in enumerate(lines(current['text'])) if quote in p),None)
        output.append(dict(issue_id=target['id'], chapter=chapter, category=target.get('category'),
                           status=status, quote=quote if paragraph else '', paragraph=paragraph,
                           reason=('原意见仅涉及普通动作或句式偏好，不构成可自动修订的情节重复；正文保留。' if advisory else
                                   row.get('reason') if isinstance(row.get('reason'), str) else '未获得可核验的修后结论'),
                           source_revision=target.get('revision'), revision=revision['id']))
    return output


def repair_targets(existing, issues, chapter, revision):
    by_id = {i['id']: i for i in existing}
    text = revision['chapters'][chapter - 1]['text']
    for issue in issues:
        by_id[issue['id']] = dict(issue, before_hash=digest(text), revision=revision['id'])
    return list(by_id.values())


def impact_report(revision, data):
    data=canonical_review(revision,data)
    rows=data.get('dependency_checks', [])
    rows=rows if isinstance(rows,list) else []
    results=[]
    for impact in revision.get('impacts',[]):
        matches=[r for r in rows if isinstance(r,dict) and r.get('chapter')==impact['chapter']]
        row=matches[0] if len(matches)==1 else {}
        valid=anchored_quote(revision,impact['chapter'],row.get('quote'))
        chapter=next((c for c in revision['chapters'] if c['number']==impact['chapter']),None)
        p=row.get('quote_paragraph')
        if chapter and type(p) is int and 1<=p<=len(lines(chapter['text'])) and row.get('quote')==lines(chapter['text'])[p-1]:
            valid=p
        status=row.get('status') if valid and row.get('status') in {'pass','issue','uncertain'} else 'unchecked'
        results.append(dict(impact,status=status,quote=row.get('quote','') if valid else '',paragraph=valid or None,
                            reason=row.get('reason','') if isinstance(row.get('reason'),str) else ''))
    return results


def automatic_issue(issue):
    """Evidence existence is not proof of a literary inference. Narrow automatic scope."""
    category=issue.get('category','')
    reason=issue.get('reason','')
    quote=issue.get('quote','')
    if advisory_issue(issue) or self_disavowed(issue):
        return False
    if issue.get('target') in {'title','lead'}:
        check=issue.get('adjudication') or {}
        return (issue.get('metadata_authorized') is True and category=='因果' and issue.get('defect_type')=='contradiction'
            and check.get('valid') is True and check.get('disposition')=='confirmed'
            and any(e.get('chapter',0)>0 for e in check.get('evidence',[]) if isinstance(e,dict)))
    # A preference mislabeled as a defect must not gain automatic write permission.
    if re.search(r'略显|平淡|生硬|情感升华|削弱|逃避而非|第一人称无法预知.{0,8}判决|缺乏.{0,20}(张力|铺垫|描述|交代|说明|前提)|未直接重复|不构成.{0,6}(错误|越界|矛盾)|无问题|无越界|非越界|冗余|重复陈述|完全重复叙述|概括|逻辑张力|虽非.{0,6}矛盾|未交代|缺少交代|空间逻辑存疑|不可能.{0,35}(转交|交接|收信)',reason):
        return False
    if category == '视角':
        from .control import source_cues
        if re.search(r'我猜|我想他|我担心|我以为|我推测|后来.{0,12}告诉我',source_cues(quote)):
            return False
        def narration(text):
            return re.sub(r'“[^”]*”|「[^」]*」|"[^\"]*"', '', source_cues(text))
        current = narration(quote)
        if re.search(r'告诉我|对我说|我听见|我读到|录音|信中|日记中', current):
            return False
        mental = re.search(r'(?P<subject>他|她|[\u4e00-\u9fff]{2,4})(?:心里(?:暗自)?(?:想|决定)|心想|心中暗想|内心认定)', current)
        unreadable_mind = mental and not mental.group('subject').endswith('我')
        # In-room presence supports a normal view; it cannot prove absence.
        # A merely existing secondary quotation must never authorize a rewrite.
        missing = r'我(?:并|始终|从来|当天|那天)?(?:不在|没在|没有去|没去|未去|没有到|没到|未到|拒绝去)'
        unavailable = re.search(missing, current) or any(
            re.search(missing, narration(e.get('quote', ''))) for e in issue.get('related_evidence', []) if isinstance(e,dict))
        judgment=issue.get('adjudication') or {}
        independently_confirmed=(judgment.get('valid') is True and judgment.get('disposition')=='confirmed'
            and any(e.get('chapter')==issue.get('chapter') for e in judgment.get('evidence',[]) if isinstance(e,dict)))
        return issue.get('defect_type') == 'pov_leak' and bool(unreadable_mind or unavailable or issue.get('grounded_pov') is True or independently_confirmed)
    if category == '重复':
        if re.search(r'丰富动作|动作(?:变化|层次)|调整台词|情绪递进|呼喊场景|同一情绪动作|缺乏.{0,8}(?:递进|新意)|排比句|金句',reason):return False
        if re.fullmatch(r'(?:我)?(?:甚至)?(?:没有|没|不)(?:回头|侧目|停顿)[。！]?|[\u4e00-\u9fff]{2,4}[！!…。]*',quote):return False
        if re.search(r'想起|回忆|回想|记得.{0,12}说|说过的',quote):
            return False
        related=[e for e in issue.get('related_evidence',[]) if isinstance(e,dict) and e.get('quote')]
        # The same paragraph occurrence, including nested snippets of it,
        # cannot be its own second occurrence. Unknown locations require
        # different quotations; the review stage supplies canonical positions.
        distinct=any((e.get('chapter'),e.get('paragraph')) != (issue.get('chapter'),issue.get('paragraph'))
                     if all(type(v) is int for v in (e.get('chapter'),e.get('paragraph'),issue.get('chapter'),issue.get('paragraph')))
                     else e['quote']!=quote and not (e['quote'] in quote or quote in e['quote']) for e in related)
        return issue.get('defect_type') == 'replayed_event' and distinct
    if category == '因果':
        # A character's boast, accusation or promise is not an objective state.
        spoken=re.sub(r'“[^”]*”|「[^」]*」|"[^"]*"','',quote)
        if quote and not re.search(r'[\u4e00-\u9fffA-Za-z0-9]',spoken):
            return False
        return issue.get('defect_type') == 'contradiction' and bool(issue.get('related_evidence'))
    if category == '称谓':
        return issue.get('defect_type') == 'identity_name' and bool(issue.get('related_evidence'))
    return False
