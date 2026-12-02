"""Local, evidence-based guards shared by new repairs and saved-response replay.

These checks cover explicit arithmetic and new literal repetition. They do not
infer general story truth or turn character claims into confirmed facts.
"""
from collections import Counter
import re
from .repair_brief import sentences
from .repetition import adjacent_copies, deliberate_repeat, sentence_units
from .departure import departure_conflicts, conflict_key


def number(text):
    if text.isdecimal():return int(text)
    if text in {'半'}:return .5
    table=dict(zip('零一二三四五六七八九',[0,1,2,3,4,5,6,7,8,9]));table['两']=2
    if text in table:return table[text]
    if '十' in text:
        left,right=text.split('十',1)
        if (not left or left in table) and (not right or right in table):
            return table.get(left,1)*10+table.get(right,0)
    return None


def clock_times(text, night=False):
    pattern=r'(?P<period>凌晨|上午|早上|下午|晚上|夜里|深夜|中午)?\s*(?P<h>\d{1,2}|[零一二三四五六七八九十两]{1,3})(?:[：:](?P<digit>\d{2})|点(?:(?P<half>半)|(?P<m>\d{1,2}|[零一二三四五六七八九十两]{1,3})分?)?)'
    result=[]
    for match in re.finditer(pattern,text):
        hour=number(match['h']); minute=30 if match['half'] else number(match['digit'] or match['m'] or '0')
        if hour is None or minute is None or not 0<=hour<24 or not 0<=minute<60:continue
        period=match['period']; current_night=period in {'下午','晚上','夜里','深夜'} or (not period and night)
        if current_night and 0<hour<12:hour+=12
        if (period in {'凌晨','晚上','夜里','深夜'} or not period and current_night) and hour==12:hour=0
        result.append(dict(minutes=int(hour*60+minute),quote=match[0],start=match.start(),end=match.end()))
    return result


def temporal_conflict(previous, current):
    prior=clock_times(previous)
    if not prior:return None
    elapsed=re.search(r'(?P<n>\d+|[一二三四五六七八九十两]{1,3}|半)(?:个)?(?P<unit>分钟|小时)(?:以)?后',current)
    if not elapsed:return None
    # Explicit memories and unreliable clocks are separate narrative sources.
    if re.search(r'回忆|想起|那年|上周|时钟.{0,8}(坏|不准|错|快了|慢了)|钟.{0,8}(坏|不准|快了|慢了)',current):return None
    quantity=number(elapsed['n'])
    if quantity is None:return None
    following=clock_times(current[elapsed.end():],night=prior[-1]['minutes']>=12*60)
    if not following:return None
    actual=following[0]; expected=(prior[-1]['minutes']+quantity*(60 if elapsed['unit']=='小时' else 1))%1440
    if actual['minutes']==expected:return None
    return dict(kind='time_arithmetic',premise=prior[-1]['quote'],elapsed=elapsed[0],
        claim=actual['quote'],expected_minutes=int(expected),actual_minutes=actual['minutes'],
        reason=f"前文{prior[-1]['quote']}，{elapsed[0]}应为{int(expected)//60:02d}:{int(expected)%60:02d}，当前仍为{actual['quote']}")


def new_repetitions(before, after, instruction=''):
    def fragments(text):
        result=[]
        for sentence in sentences(text):
            if len(re.sub(r'\W','',sentence))>=18:result.append(sentence)
            # A newly copied action is still repetition when only its trailing
            # description differs. Ignore short/common dialogue and gestures.
            if '，' in sentence:
                result.extend(p.strip() for p in sentence.split('，')[:-1]
                    if len(re.sub(r'\W','',p))>=12)
        return result
    old=Counter(fragments(before));new=Counter(fragments(after))
    result=[dict(kind='new_literal_replay',quote=q,before_count=old[q],after_count=n,
        reason='修改新增了完整动作或结果的重复：'+q[:80]) for q,n in new.items() if n>max(1,old[q])]
    def adjacent(text):
        blocks=[p.strip() for p in text.splitlines() if p.strip()]
        found=Counter()
        for width in range(2,5):
            for i in range(len(blocks)-2*width+1):
                a=blocks[i:i+width]
                if a==blocks[i+width:i+2*width] and len(set(a))>1 and len(re.sub(r'\W','',''.join(a)))>=8:
                    found['\n'.join(a)]+=1
        return found
    old_blocks,new_blocks=adjacent(before),adjacent(after)
    result.extend(dict(kind='new_adjacent_replay',quote=q,before_count=old_blocks[q],after_count=n,
        reason='修改新增了连续对白或动作块的重复：'+q[:80]) for q,n in new_blocks.items() if n>old_blocks[q])
    old_runs = Counter()
    for row in adjacent_copies(before, instruction):
        old_runs[row['quote']] += len(row['occurrences'])-1
    new_runs = adjacent_copies(after, instruction)
    old_counts = Counter(u['quote'] for u in sentence_units(before))
    new_counts = Counter(u['quote'] for u in sentence_units(after))
    totals = Counter()
    for row in new_runs:
        totals[row['quote']] += len(row['occurrences'])-1
    seen = {r['quote'] for r in result}
    for row in new_runs:
        q = row['quote']
        if q not in seen and totals[q] > old_runs[q] and new_counts[q] > max(1, old_counts[q]):
            result.append(dict(row, kind='new_adjacent_sentence_replay',
                before_count=old_counts[q], after_count=new_counts[q],
                reason='修改新增了相邻原样叙述，第'+str(row['paragraph'])+'段：'+q[:80]))
            seen.add(q)
    return [r for r in result if not deliberate_repeat(after, r['quote'], instruction)]


def causal_requests(requests, issues):
    categories={i['id']:i.get('category') for i in issues}
    return [r for r in requests if r.get('kind')!='boundary' and (categories.get(r['issue_id'])=='因果' or
        re.search(r'矛盾|因果|归属|去向|一次性|永久失效|时间.{0,8}(修正|修复|错误)|修正.{0,12}时间',r['instruction']))]


def source_context(revision, number, instruction, issues=(), after=None):
    # One bounded view of original adjacent chapters, with canonical positions.
    result=[]
    for chapter in revision['chapters']:
        same=chapter['number']==number
        if chapter['number'] not in {number-1,number+1} and not (same and issues):continue
        lines=[p.strip() for p in chapter['text'].splitlines() if p.strip()]
        if same:
            # Within-chapter contradictions need unchanged within-chapter
            # premises too. Never use a changed/new sentence to certify itself.
            following=[p.strip() for p in after.splitlines() if p.strip()] if after is not None else lines
            selected=[(i,p) for i,p in enumerate(lines,1) if p in following]
            total=0
            for i,p in selected:
                if total+len(p)>2400:break
                result.append(dict(chapter=number,paragraph=i,text=p));total+=len(p)
            continue
        query=set(re.findall(r'[\u4e00-\u9fff]{2,6}',instruction))
        selected=[(i,p) for i,p in enumerate(lines,1) if any(q in p for q in query)]
        adjacent=list(enumerate(lines,1))[-4:] if chapter['number']<number else list(enumerate(lines,1))[:4]
        # The ordinary repair prompt also exposes the adjacent tail/opening.
        # Its literal evidence must remain eligible even if token selection
        # finds only another paragraph in the same scene.
        selected=sorted(set(selected+adjacent))
        total=0
        for i,p in selected:
            if total+len(p)>2400:break
            result.append(dict(chapter=chapter['number'],paragraph=i,text=p));total+=len(p)
    return result


def mechanical_report(before, after, previous='', instruction=''):
    failures=[]
    failures+=new_repetitions(before,after,instruction)
    old_departures = {conflict_key(r) for r in departure_conflicts([
        dict(number=0,text=previous),dict(number=1,text=before)]) if r['chapter']==1}
    failures.extend(r for r in departure_conflicts([dict(number=0,text=previous),dict(number=1,text=after)])
        if r['chapter']==1 and conflict_key(r) not in old_departures)
    conflict=temporal_conflict(previous,after)
    if conflict and (re.search(r'时间|几点|时钟|小时|分钟',instruction) or not temporal_conflict(previous,before)):
        failures.append(conflict)
    return dict(passed=not failures,failures=failures)


def fact_proof(requests, issues, validation, text, context):
    """Compare changed claims with anchored premises, never generic approvals."""
    required=causal_requests(requests,issues)
    if not required:return []
    rows=validation.get('fact_checks',[])
    rows=rows if isinstance(rows,list) else []
    results=[]
    for request in required:
        matches=[r for r in rows if isinstance(r,dict) and r.get('request_id')==request['id']]
        row=matches[0] if len(matches)==1 else {}
        quote=row.get('after_quote','');premise=row.get('premise_quote','')
        source=False
        if isinstance(premise,str) and premise:
            blocks=[];last=None
            for s in sorted((s for s in context if s['chapter']==row.get('premise_chapter')),key=lambda s:s['paragraph']):
                if last is None or s['paragraph']!=last+1:blocks.append(s['text'])
                else:blocks[-1]+='\n'+s['text']
                last=s['paragraph']
            source=any(block.count(premise)==1 for block in blocks)
        from .repair_references import paragraph_quote
        pinned=paragraph_quote(text,row.get('after_evidence'))
        evidence=isinstance(quote,str) and bool(quote) and (text.count(quote)==1 or pinned==quote)
        premise_ref=row.get('premise_evidence')
        if isinstance(premise_ref,dict) and type(premise_ref.get('paragraph')) is int:
            source=any(s['chapter']==premise_ref.get('chapter') and s['paragraph']==premise_ref['paragraph']
                and s['text']==premise for s in context)
        status=row.get('status') if source and evidence and row.get('no_new_assumptions') is True and row.get('no_regression') is True and row.get('status') in {'resolved','unresolved'} else 'uncertain'
        # Persistent state may be maintained, removed from the conflicting
        # claim, or explicitly distinguished from another object. A bare
        # change of storage/time words is not a state-resolution proof.
        if status=='resolved' and row.get('resolution')=='same_entity_same_state':
            a=row.get('premise_value');b=row.get('after_value')
            if not isinstance(a,str) or not a or a!=b:status='unresolved'
        if status=='resolved' and row.get('resolution')=='distinct_entity' and not re.search(r'另[一把个块张辆件]|备用|自己.{0,6}(?:那把|那块)',quote):
            status='uncertain'
        if status=='resolved' and row.get('resolution') not in {'same_entity_same_state','distinct_entity','remove_conflicting_claim','correct_time','documented_transition'}:
            status='uncertain'
        results.append(dict(request_id=request['id'],issue_id=request['issue_id'],status=status,
            quote=quote if evidence else '',reason=row.get('reason') or '未取得当前事实与前章约束一致的证据'))
    return results
