"""Small source index; a matched phrase is a clue, never an asserted fact."""
import re
from .primitives import digest
from .quality import lines

PATTERNS = {
    'event': r'决定|离婚|签(?:字|署|完)|归还|交还|取回|搬出|搬入|拒绝|答应',
    'time': r'上周|当天|周[一二三四五六日天]|次日|第二天|几个月|出院后|此前',
    'state': r'住院|出院|留院|挂失|冻结|还在|仍在|不在|受伤|病房|钥匙|银行卡',
    'evidence': r'监控|录像|录音|病历|检查结论|记录|短信|证据|截图|硬盘',
}


def chapter_sources(chapter):
    rows = []
    paragraphs = lines(chapter['text'])
    for number, paragraph in enumerate(paragraphs, 1):
        hits = {kind: re.search(pattern, paragraph) for kind, pattern in PATTERNS.items()}
        kinds = [kind for kind, match in hits.items() if match]
        if not kinds:
            continue
        start = max(0, min(m.start() for m in hits.values() if m) - 35)
        quote = paragraph[start:start + 160]
        rows.append(dict(chapter=chapter['number'], paragraph=number, quote=quote, kinds=kinds,
            source_hash=digest(chapter['text']), semantic_status='source_excerpt',
            id=digest([chapter['number'], number, quote])))
    chosen = {}
    for kind in PATTERNS:
        candidates = [r for r in rows if kind in r['kinds']]
        for row in sorted(candidates, key=lambda r:(-len(r['kinds']), abs(r['paragraph'] - len(paragraphs) / 2)))[:2]:
            chosen[row['id']] = row
    return sorted(chosen.values(), key=lambda r:r['paragraph'])


def source_index(revision):
    stored = revision.get('continuity_sources', [])
    rows = []
    for chapter in revision['chapters']:
        paragraphs = lines(chapter['text'])
        valid = [r for r in stored if r.get('chapter') == chapter['number'] and
                 r.get('source_hash') == digest(chapter['text']) and
                 type(r.get('paragraph')) is int and 1 <= r['paragraph'] <= len(paragraphs) and
                 r.get('quote') and r['quote'] in paragraphs[r['paragraph'] - 1]]
        rows.extend(valid or chapter_sources(chapter))
    return rows
