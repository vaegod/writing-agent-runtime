from __future__ import annotations
import math
from collections import Counter
from .primitives import Conflict
from .story import scenes, allocate
from .control import chars
def paragraphs(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


def join_fragment(old, new):
    for size in range(min(len(old), len(new)), 0, -1):
        if old[-size:] == new[:size]:
            return old + new[size:]
    return old + "\n" + new


def collapse_loops(text, allowed_quotes=None, protected_quotes=()):
    """Collapse only a long, exactly repeated adjacent block.

    Models sometimes return one complete scene twice when a continuation call
    loses its boundary.  The old implementation only handled three or more
    repeats and searched blocks of at most twelve paragraphs, so a normal
    20--30 paragraph scene duplicated twice still reached the quality gate.
    A block must contain several paragraphs and enough text before it is
    collapsed; short repeated dialogue or a deliberate refrain is left alone
    for editorial review.
    """
    lines=paragraphs(text)
    output=[]
    cursor=0
    changed=False
    while cursor<len(lines):
        found=False
        remaining=len(lines)-cursor
        # Search the largest blocks first.  This catches a duplicated full
        # scene before smaller repeated dialogue inside that scene.  We still
        # score every candidate because a periodic three-paragraph block can
        # also appear as a larger window (for example 3 lines repeated 9
        # times is also 12 lines repeated twice).
        max_width=min(96, remaining//2)
        best=None
        for width in range(max_width, 0, -1):
            block=lines[cursor:cursor+width]
            block_chars=sum(map(len,block))
            if block_chars < (80 if width >= 4 else 50):
                continue
            block_text='\n'.join(block)
            if any(q and q in block_text for q in protected_quotes):
                continue
            if allowed_quotes is not None and not any(q and q in block_text for q in allowed_quotes):
                continue
            # Usually the second copy is adjacent.  A continuation can also
            # insert one to three closing paragraphs before restarting the
            # scene; retain those paragraphs while dropping the second copy.
            for gap in range(0,4):
                second_start=cursor+width+gap
                if lines[second_start:second_start+width]!=block:
                    continue
                # ``second_start`` already points at the second copy.  Keep
                # the number of copies after the first one separate so a
                # gapped two-copy scene is accepted as well.
                copies_after_first=1
                while lines[second_start+copies_after_first*width:second_start+(copies_after_first+1)*width]==block:
                    copies_after_first+=1
                total_copies=copies_after_first+1
                # Short blocks (including a single repeated paragraph) need
                # three repeats to avoid deleting a deliberate callback; a
                # full scene (four or more paragraphs) is safe after two
                # exact copies.  A gapped repeat must be a long block.
                if not (total_copies>=2 and (width >= 4 or total_copies >= 3)):
                    continue
                if gap and width < 8:
                    continue
                coverage=width*total_copies
                score=(coverage,total_copies,-gap,-width)
                if best is None or score>best[0]:
                    best=(score,block,width,copies_after_first,gap)
        if best is not None:
            _,block,width,copies_after_first,gap=best
            output.extend(block)
            if gap:
                output.extend(lines[cursor+width:cursor+width+gap])
                cursor+=width+gap+width*copies_after_first
            else:
                cursor+=width*(1+copies_after_first)
            changed=found=True
        if not found:
            output.append(lines[cursor]);cursor+=1
    return "\n".join(output) if changed else text


def strip_prefix_replay(prefix, text):
    """Remove a long continuation that starts by replaying ``prefix``.

    A continuation call can ignore the boundary and return the previous unit
    again. Paragraph-level exact matching is deliberately conservative: at
    least four paragraphs and 55% of the returned text must match one
    contiguous prefix region before anything is removed. The unmatched tail
    is retained as actual new progress; ``None`` means ordinary prose.
    """
    previous=paragraphs(prefix)
    current=paragraphs(text)
    if len(previous)<4 or len(current)<4:
        return None
    best=(0,0)
    for start in range(len(previous)):
        matched=0
        while matched<len(current) and start+matched<len(previous) and current[matched]==previous[start+matched]:
            matched+=1
        if matched>best[0]:
            best=(matched,start)
    matched,start=best
    if matched<4:
        return None
    matched_chars=sum(map(len,current[:matched]))
    current_chars=sum(map(len,current))
    if matched_chars<120 or matched_chars<current_chars*.55:
        return None
    return '\n'.join(current[matched:])


def tail_after_anchor(prefix, text):
    """Return prose after the last exact paragraph shared with ``prefix``."""
    previous=paragraphs(prefix)
    for anchor in reversed(previous):
        if len(anchor)<12:
            continue
        position=text.rfind(anchor)
        if position>=0:
            tail=text[position+len(anchor):].strip()
            if tail:
                return tail
    return None


def bounded_paragraphs(text, maximum):
    """Keep complete paragraphs without exceeding a character ceiling."""
    if chars(text)<=maximum:
        return text.strip()
    kept=[]
    total=0
    for paragraph in paragraphs(text):
        cost=chars(paragraph)+(1 if kept else 0)
        if total+cost>maximum:
            break
        kept.append(paragraph)
        total+=cost
    return '\n'.join(kept)


def generation_loop(text):
    lines=[p for p in paragraphs(text) if len(p)>=15]
    if len(lines)<8:
        return False
    counts=Counter(lines)
    repeated=sum(len(line)*(count-1) for line,count in counts.items() if count>=4)
    return repeated > len(text)*.18 or len(collapse_loops(text)) < len(text)*.75


def normalize_plan(data, brief, existing=None):
    items = data.get("chapters", [])
    count = brief["chapter_count"]
    if not isinstance(items,list) or len(items) != count or any(not isinstance(c,dict) or not c.get("goal") for c in items):
        raise Conflict("大纲章节数或章节目标不符合要求，请修正大纲后继续")
    try:
        weights = [float(str(c.get("target_chars",1000)).removesuffix("字")) for c in items]
        if any(not math.isfinite(w) or w<=0 for w in weights):
            raise ValueError()
    except (ValueError,TypeError):
        raise Conflict("各章目标字数必须为正数")
    sizes = [n+1 for n in allocate(brief['target_chars']-count,weights)]
    for i, c in enumerate(items):
        c.update(number=i+1, target_chars=sizes[i])
        c.setdefault("scenes", [c["goal"]])
        c.setdefault("forbidden_future", "后续章节尚未发生的事件")
    items[-1]["target_chars"] += brief["target_chars"]-sum(c["target_chars"] for c in items)
    if existing:
        for i, chapter in enumerate(existing):
            items[i] = chapter
        tail=items[len(existing):]
        if tail:
            remaining=brief["target_chars"]-sum(c["target_chars"] for c in existing)
            if remaining<len(tail)*100:
                remaining=len(tail)*100
                data["allocation_note"]="已写章节的计划篇幅已占满新目标；暂为后续每章保留至少100字，请确认目标或减少后续章节。"
            tail_sizes=[n+1 for n in allocate(remaining-len(tail),[c['target_chars'] for c in tail])]
            for c,size in zip(tail,tail_sizes):c['target_chars']=size
    for c in items:
        c['scene_tasks'] = scenes(c)
        c['scenes'] = [s['event'] for s in c['scene_tasks']]
    return data

