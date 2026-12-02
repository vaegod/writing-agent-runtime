"""Deterministic length accounting and evidence-bound generation controls."""
import math
import re

from .primitives import digest, Conflict
from .story import allocate, scenes, valid_fact


def chars(text):
    return len(re.sub(r'\s', '', text))


def chapter_limits(brief):
    minimum = brief.get('chapter_min_chars')
    maximum = brief.get('chapter_max_chars')
    if type(minimum) is not int or type(maximum) is not int or minimum > maximum:
        return None, None
    return minimum, maximum


def rolling_length_budget(revision, book, chapter_number, prefix='', unit_target=0, future_targets=()):
    """Return a conservative live character budget for the next scene.

    The final maximum remains the author's hard boundary, while a small
    reserve and minimum future allocations stop an early scene from consuming
    the whole book budget.  This is a generation recommendation, not a
    destructive truncation rule.
    """
    brief = book.get('brief', {})
    maximum = brief.get('max_total_chars')
    if type(maximum) is not int:
        maximum = brief.get('target_chars', 0)
    committed = sum(chars(c.get('text', '')) for c in revision.get('chapters', [])) + chars(prefix)
    remaining = max(0, maximum - committed)
    future = [int(v) for v in future_targets if isinstance(v, (int, float)) and v > 0]
    future_floor = sum(max(100, math.ceil(v * .7)) for v in future)
    reserve = max(200, math.ceil(maximum * .05)) if maximum else 0
    available = max(0, remaining - future_floor - reserve)
    target = max(1, int(unit_target or 1))
    recommended = min(target, available) if available else 0
    return dict(chapter=chapter_number, committed_chars=committed,
                remaining_chars=remaining, future_floor_chars=future_floor,
                reserve_chars=reserve, available_chars=available,
                plan_target_chars=target, generation_target_chars=recommended,
                soft_min_chars=max(1, math.floor(max(1, recommended) * .8)),
                soft_max_chars=math.ceil(max(1, recommended) * 1.25),
                pressure=recommended < target,
                hard_exhausted=remaining <= future_floor)


def soft_length_outlier(actual, target, minimum_ratio=.8, maximum_ratio=1.25):
    if not isinstance(target, (int, float)) or target <= 0:
        return False
    return actual < target * minimum_ratio or actual > target * maximum_ratio


def source_cues(text):
    # "没有告诉我" is evidence of missing access, not a reported source.
    return re.sub(r'(?:从来没有|从没有|没有|未曾|从未|不曾|并未|没).{0,4}(?:告诉|转述|听说|听到|听见|对.{0,6}说)', '', text)


def writing_units(chapter, brief, max_output):
    # Existing books may not have the newer scene_chars field. A short-story
    # scene should normally be generated in one transaction; splitting every
    # 800 Chinese characters creates an artificial continuation boundary and
    # is a major source of repeated openings. Explicit author values still win.
    reference = brief['scene_chars'] if 'scene_chars' in brief else 1600
    chapter_min, chapter_max = chapter_limits(brief)
    # A 1,000–1,200-character short-story chapter is one natural writing
    # transaction. If a stored scene reference is a few characters below the
    # chapter ceiling (for example 1,196 vs. 1,200), splitting it creates an
    # artificial continuation boundary and invites the model to replay the
    # first half. Let the explicit chapter ceiling widen the scene capacity;
    # genuinely larger scenes still split by the model output capacity.
    scene_capacity = max(reference, chapter_max or 0)
    capacity = max(50, min(scene_capacity, max(512, int(max_output * .6))))
    units = []
    for scene in scenes(chapter):
        size = scene['target_chars']
        if size <= 0:
            raise Conflict('场景数量与计划篇幅不相容，请调整场景或篇幅，不能静默跳过事件')
        # Skill chapter ranges apply to the merged chapter.  Do not turn a
        # 1,000–1,200-character chapter into several 300–400-character
        # pseudo-chapters; that creates artificial continuations and makes the
        # model stop in the middle of a scene.  Scene/beat targets remain soft
        # guidance, while the final merged unit carries the chapter gate.
        beat_capacity = capacity
        count = max(1, math.ceil(size / beat_capacity))
        for index, target in enumerate(allocate(size, [1] * count)):
            unit=dict(scene=scene, id=f"{scene['id']}-part-{index+1}",
                      part=index+1, parts=count, target_chars=target)
            units.append(unit)
    if units:
        units[-1]['chapter_end'] = True
    return units


def length_report(revision, book, scope=None):
    """Distribute correction without charging all earlier excess to the ending."""
    chapter_plans = {c['number']: c for c in book['plan']['chapters']}
    counts = {c['number']: chars(c['text']) for c in revision['chapters']}
    target = book['brief']['target_chars']
    configured_maximum = book['brief'].get('max_total_chars')
    maximum_total = configured_maximum
    tolerance = book['brief'].get('length_tolerance', .1)
    total = sum(counts.values())
    complete = len(counts) == book['brief']['chapter_count']
    if type(maximum_total) is not int:
        maximum_total = math.floor(target*(1+tolerance))
    status = 'within_range' if target*(1-tolerance) <= total <= maximum_total else 'over' if total > maximum_total else 'under'
    if not complete:
        status = 'in_progress'
    eligible = [n for n in counts if not scope or n in scope]
    targets = {n: chapter_plans[n]['target_chars'] for n in eligible}
    # Keep untouched chapters fixed in scoped edits. The author can see when
    # their requested scope cannot accommodate the full-book target.
    lower_total = math.ceil(target*(1-tolerance))
    # Expand to the requested minimum, not to the maximum allowed manuscript.
    desired_total = lower_total if status == 'under' else min(target, maximum_total)
    required = desired_total - sum(v for n, v in counts.items() if n not in eligible)
    chapter_min, chapter_max = chapter_limits(book['brief'])
    has_chapter_contract = chapter_min is not None and chapter_max is not None
    minimums = {n: chapter_min or 1 for n in eligible}
    maximums = {n: chapter_max or maximum_total for n in eligible}
    feasible = bool(eligible) and sum(minimums.values()) <= required <= sum(maximums.values())
    if complete and status in {'over', 'under'} and eligible and feasible:
        remaining = required-sum(minimums.values())
        adjusted = dict(minimums)
        open_chapters = list(eligible)
        while remaining and open_chapters:
            shares = allocate(remaining, [targets[n] for n in open_chapters])
            for n, share in zip(open_chapters, shares):
                added = min(share, maximums[n]-adjusted[n])
                adjusted[n] += added
                remaining -= added
            open_chapters = [n for n in open_chapters if adjusted[n] < maximums[n]]
        targets = adjusted
    actions = []
    # Total-only correction does not impose uniform chapter lengths on
    # manuscripts already inside the author's full-book range.
    if has_chapter_contract or type(configured_maximum) is int:
        for n in eligible:
            planned = chapter_plans[n]['target_chars']
            needs_total = complete and status in {'over', 'under'} and feasible
            severe = has_chapter_contract and (counts[n] < chapter_min or counts[n] > chapter_max)
            if (needs_total and counts[n] != targets[n]) or severe:
                goal = max(chapter_min or 1, min(chapter_max or maximum_total, targets[n]))
                actions.append(dict(chapter=n, actual_chars=counts[n], target_chars=goal,
                                    planned_chars=planned, minimum_chars=minimums[n]))
    return dict(actual_chars=total, target_chars=target, max_total_chars=maximum_total, tolerance=tolerance,
                lower=lower_total, upper=maximum_total,
                status=status, scope_feasible=feasible, chapters=actions)


def event_replays(revision):
    """Matching extracted events are leads, never automatic truth or deletion."""
    sources={c['number']:c['text'] for c in revision['chapters']}
    facts = [f for f in revision.get('facts', []) if valid_fact(f, revision['chapters'])
             and f.get('kind') == 'event' and f.get('event_mode') == 'occurrence'
             and isinstance(f.get('quote'),str) and bool(f['quote']) and f['quote'] in sources.get(f.get('chapter'),'')
             and all(f.get(k) for k in ('subject', 'action', 'object', 'after'))]
    leads = []
    seen = {}
    for fact in sorted(facts, key=lambda f:(f['chapter'], f.get('paragraph', 0))):
        # Explicitly different times/outcomes represent separate occurrences.
        key = tuple(re.sub(r'\s', '', fact.get(k, '')) for k in ('subject','action','object','time','before','after'))
        prior = seen.get(key)
        if prior and (prior['chapter'],prior.get('paragraph')) != (fact['chapter'],fact.get('paragraph')) and not re.search(r'回忆|想起|说过|记得', fact['quote']):
            raw = dict(chapter=fact['chapter'], paragraph=fact['paragraph'], quote=fact['quote'],
                       category='重复', defect_type='replayed_event', status='pending', origin='event_memory',
                       reason='两处抽取的参与人、动作、对象与结果相同；需回到正文判断是否同一事件重演。',
                       suggestion='比较发生时间、信息变化和新后果，保留合理回忆及再次发生。',
                       related_evidence=[dict(chapter=prior['chapter'], paragraph=prior['paragraph'], quote=prior['quote'])])
            leads.append(dict(raw, id=digest(raw), revision=revision['id']))
        else:
            seen[key] = fact
    return leads


def pov_leads(revision, book):
    if book['brief'].get('pov', '第一人称') not in {'第一人称', 'first_person'}:
        return []
    cast=book['plan'].get('characters') or []
    if not isinstance(cast,list):cast=[]
    people = [p['name'] for p in cast if isinstance(p,dict) and isinstance(p.get('name'),str) and p['name']]
    from .story import narrator_name
    narrator = narrator_name(book['brief'],book['plan'])
    if not isinstance(narrator,str) or narrator.strip() in {'','我','主角','原稿中的我','叙述者'}:narrator=None
    subjects = ['他', '她'] + [p for p in people if p != narrator]
    pattern = re.compile(r'(?:'+ '|'.join(re.escape(p) for p in subjects) +r')(?:心里想|心想|心中暗想|暗暗决定|心里暗自决定|内心认定)')
    self_pattern=re.compile(r'(?:^|[。！？；，])\s*'+re.escape(narrator)+r'(?:正(?:在)?|也|已经)?(?:走|站|看|觉得|想|说|坐|拿|推|把|递|低头|抬头)') if narrator else None
    leads = []
    for chapter in revision['chapters']:
        blocks=[p.strip() for p in chapter['text'].splitlines() if p.strip()]
        # A later switch to the narrator in another location exposes the
        # complete preceding remote scene, including remnants left by a patch.
        # This is a lead for independent adjudication, never a deletion rule.
        for index, paragraph in enumerate(blocks):
            if index<2 or not re.search(r'城市另一端|城市的另一端|另一处|另一边',paragraph):
                continue
            before='\n'.join(blocks[:index]); narration=source_cues(re.sub(r'“[^”]*”|「[^」]*」|"[^"]*"','',before))
            after=source_cues(re.sub(r'“[^”]*”|「[^」]*」|"[^"]*"','', '\n'.join(blocks[index:index+4])))
            if ('我' in narration or not any(person in narration for person in subjects)
                    or not re.search(r'我(?:正(?:在)?|已经|仍)?(?:坐|站|在|走|看|听|拿|捧)',after)
                    or re.search(r'告诉我|对我说|听说|据说|我记得|我想起|我回忆|报道|新闻|录音|信中|日记',narration)):
                continue
            raw=dict(chapter=chapter['number'],paragraph=1,paragraph_end=index,quote=before,
                category='视角',defect_type='pov_leak',status='pending',origin='pov_rule',scope='paragraph',
                reason='后文明确切换到另一地点的第一人称叙述者；此前连续场景的全部动作与信息来源需要核验，不能只删被点名的一句。',
                suggestion='核对整个连续场景。确无原稿来源时整体删除不可知的私下场景，保留后文已有来源支持的必要事件；不得补造来源。',
                related_evidence=[dict(chapter=chapter['number'],paragraph=index+1,quote=paragraph)])
            leads.append(dict(raw,id=digest(raw),revision=revision['id']))
        for number, paragraph in enumerate(blocks, 1):
            narration = re.sub(r'“[^”]*”|「[^」]*」|"[^"]*"', '', paragraph)
            mental=pattern.search(narration)
            self_shift=self_pattern.search(narration) if self_pattern and not re.search(r'我读|报道|记录|信里|信中|帖子|故事里',narration) else None
            if self_shift or mental and not re.search(r'告诉我|对我说|后来.*告诉|我猜|我推测|我想他|我以为|我担心|回忆|想起', source_cues(narration)):
                start=max(0,paragraph.rfind((self_shift or mental).group())-35)
                raw = dict(chapter=chapter['number'], paragraph=number, quote=paragraph[start:start+160],
                           category='视角', defect_type='pov_leak', status='pending', origin='pov_rule',
                           reason='第一人称叙述者被改用姓名叙述；需要核对是否引用或他人说法。' if self_shift else '叙述直接给出他人内心，当前段落没有明确来源；需要核对前后文。',
                           suggestion='核对我是否亲闻、获得转述或明确推测，禁止凭空补来源。')
                leads.append(dict(raw,id=digest(raw),revision=revision['id']))
    return leads


def conflicting_event_evidence(issue, revision):
    if issue.get('category') not in {'重复','因果'}:
        return False
    facts=[f for f in revision.get('facts',[]) if valid_fact(f,revision['chapters'])]
    def cited(chapter,quote):
        return [f for f in facts if f.get('chapter')==chapter and f.get('quote') and
                (f['quote'] in quote or quote in f['quote'])]
    current=cited(issue.get('chapter'),issue.get('quote',''))
    prior=[f for e in issue.get('related_evidence',[]) for f in cited(e['chapter'],e['quote'])]
    if issue['category']=='因果':
        return bool(current and prior) and all(f.get('kind')=='character_speech' or f.get('event_mode')=='claim' or f.get('status')=='character_speech' for f in current+prior)
    for a in current:
        for b in prior:
            if a.get('kind')==b.get('kind')=='event' and a.get('event_mode')==b.get('event_mode')=='occurrence':
                for key in ('object','time','after'):
                    if a.get(key) and b.get(key) and a[key]!=b[key]:
                        return True  # Disagreement between extraction and review stays pending.
    return False


def candidate_score(text, complete, unit, book, prefix=''):
    lines = [p.strip() for p in text.splitlines() if p.strip()]
    previous = {p.strip() for p in prefix.splitlines() if chars(p) >= 25}
    duplicate = sum(chars(p) for p in lines if chars(p) > 25 and lines.count(p) >= 3)
    duplicate += sum(chars(p) for p in lines if chars(p) >= 25 and p in previous)
    headings = bool(re.search(r'(?m)^\s*(?:第[一二三四五六七八九十\d]+章|\d{1,2})\s*$', text))
    fake = dict(id='candidate', chapters=[dict(number=1,text=text)])
    target=unit['target_chars']
    measured = prefix + ('\n' if prefix and text else '') + text if unit.get('chapter_end') else text
    actual = chars(measured)
    # Normal model variance becomes a quality warning for later chapter-level
    # repair. Only extreme output is a generation failure; otherwise a useful
    # complete scene must not be discarded just because its prose is 20–60%
    # off the soft target.
    upper=max(target*1.8, target+240)
    lower=max(40, target*.3)
    minimum, maximum = chapter_limits(book['brief'])
    # Beat ranges guide generation, but only the merged chapter is a hard
    # contract. A naturally complete beat may be longer than its suggested
    # slice and still fit the final chapter range.
    if unit.get('strict_min_chars') is not None and unit.get('strict_max_chars') is not None:
        # In strict Skill mode every generated beat has its own bounded
        # slice.  Checking only the final beat lets an earlier 400-char slice
        # expand to a full chapter and causes the later continuation to fail.
        strict_min, strict_max = unit['strict_min_chars'], unit['strict_max_chars']
    elif unit.get('chapter_end'):
        strict_min, strict_max = minimum, maximum
    else:
        strict_min, strict_max = None, None
    strict_length = strict_min is not None and (actual < strict_min or actual > strict_max)
    return (int(not complete or not text.strip() or headings), int(duplicate>0),
            len(pov_leads(fake,book)), int(chars(text)>upper), int(target>=300 and chars(text)<lower),
            abs(chars(text)-(unit.get('generation_target_chars') or target))/max(1,target), int(strict_length))
