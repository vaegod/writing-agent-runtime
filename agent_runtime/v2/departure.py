"""Narrow, source-bound first-person car departure order checks.

Requires boarding AND completed departure before a second approach. Unclear
actors, quotations, non-current frames and explicit transitions abstain.
No prose is changed and no model is called.
"""
import re

from .primitives import digest
from .repetition import sentence_units


_ADV = r'(?:(?:已经|早已|刚刚|刚|随后|接着|于是|便|就|终于|也|才|又|再次|慢慢|径直|直接|缓缓|先|这才|随后也)\s*)*'
_BOARD = r'(?:上(?:了)?(?:这辆|那辆)?(?:轿车|汽车|出租车|车)|坐(?:进|入|上)(?:了)?(?:这辆|那辆)?(?:轿车(?:的后排)?|汽车(?:的后排)?|出租车(?:的后排)?|后排|副驾驶(?:座)?|副驾|驾驶座|车里|车内|车))'
_SELF_BOARD = re.compile(r'^(?:我|我们)'+_ADV+_BOARD)
_HELP_BOARD = re.compile(r'(?:扶|带|领|陪|帮|拉|推)(?:着|住)?(?:我|我们)'+_ADV+_BOARD)
_BARE_BOARD = re.compile(r'^'+_ADV+_BOARD)
_VEHICLE = r'(?:汽车|轿车|出租车|车子|车辆|这辆车|那辆车|我们的车|车)'
_AWAY = r'(?:驶离|开离|驶出|开走|驶远|驶向远方|开向远方|开向远处)'
_DEPART = re.compile(r'^'+_ADV+_VEHICLE+_ADV+_AWAY)
_DRIVER_DEPART = re.compile(r'^司机(?:把|将)?(?:汽车|轿车|车子|车)'+_ADV+r'(?:开走|驶离|开离)')
_BARE_DEPART = re.compile(r'^'+_ADV+_AWAY)
_VEHICLE_START = re.compile(r'^'+_VEHICLE+_ADV+r'(?:启动|发动)')
_APPROACH = r'(?:走向|走到|来到|走近)(?:了)?(?:车门|(?:这|那|同一)辆(?:轿车|汽车|车)(?:的)?车门|刚才那辆车(?:的)?车门)'
_SELF_APPROACH = re.compile(r'^(?:我|我们)'+_ADV+_APPROACH)
_HELP_APPROACH = re.compile(r'(?:牵|带|扶|推|拉)(?:着|住)?(?:我|我们)'+_ADV+_APPROACH)
_BARE_APPROACH = re.compile(r'^'+_ADV+_APPROACH)
_NONCURRENT = re.compile(r'回忆|想起|记得|回想|忆起|那年|那次|上周|昨天|[一二三四五六七八九十两\d]+(?:年|月|周|天)前|梦里|梦中|打算|准备|计划|设想|想象|预想|预计|假如|如果|要是|本来要|原本想|等.{0,12}才会')
_CURRENT = re.compile(r'此刻|现在|今天|回过神|回到(?:现实|眼前|当下)|拉回(?:今天|现实|眼前|当下)')
_TIME_BREAK = re.compile(r'第二天|次日|隔天|隔日|翌日|另一天|\d+天后|[一二三四五六七八九十两半]+(?:天|小时|分钟|周|个月)后|时间.{0,5}(?:循环|重置|倒流)|梦醒|醒来')
_TRANSITION = re.compile(r'(?:我|我们)'+_ADV+r'(?:下(?:了)?车|走下(?:汽车|轿车|车)|离开车厢|停在)|掉头|返回|回到|回去|抵达|到达|驶回|开回|驶到|停车|停(?:了|好|稳|住)车|停靠|靠边|'+_VEHICLE+_ADV+r'停(?:下|了|在|好|稳|住)')
_PUBLIC_OR_INSIDE = re.compile(r'公交|大巴|巴士|列车|火车|地铁|高铁|动车|车厢|过道|走道|车内走|车里走|起身走')
_OTHER_VEHICLE = re.compile(r'另一辆|另外一辆|第二辆|别人的车|朋友的车|邻居的车|对面的车|换乘')
_REPORTED = re.compile(r'告诉|说道|说过|对我说|他说|她说|我说|喊道|念道|写道|读到|发消息|录音|视频|新闻|报道|以为|猜测|觉得|认为|担心|似乎|好像|仿佛|可能|也许|大概|据说|听说')
_NEGATED = re.compile(r'没有|并未|未曾|尚未|还没|还未|不曾|不再|不会|不能|不愿|不想|无需|未能|没能|不是|并非|差点|险些|几乎|试图|尝试|企图|请求|要求|(?:没|未|不)(?:再|能|肯)?$')


def _affirmed(clause, start, end=None):
    prefix = clause[max(0,start-16):start]
    suffix = clause[end:end+16] if end is not None else ''
    conditional = end is not None and re.search(r'之前|以前|的话|前$|(?:不是|并非)(?:我|我们)',suffix)
    return not (conditional or _NEGATED.search(prefix) or re.search(r'(?:会|将|要|想|请|准备|打算|计划)(?:很快|随后|再|先|就|一起)?$',prefix))


def departure_conflicts(chapters):
    """Find only nearby, current first-person boarding/departure/approach chains.

    State lasts at most 24 sentence units and one chapter boundary. Evidence
    uses full original paragraphs, plus exact action snippets for stable diffs.
    """
    found, boarding, departed, noncurrent, sequence, last_chapter = [], None, None, False, 0, None
    for chapter in chapters:
        n = chapter['number']
        if last_chapter is not None and n not in {last_chapter,last_chapter+1}:
            boarding = departed = None
        last_chapter = n
        paragraphs = [p.strip() for p in chapter['text'].splitlines() if p.strip()]
        for unit in sentence_units(chapter['text']):
            sequence += 1
            text = unit['quote']
            if boarding and sequence-boarding['sequence']>24:
                boarding = departed = None
            if unit['quoted'] or _REPORTED.search(text) or text.endswith(('？','?')):
                continue
            if _NONCURRENT.search(text):
                noncurrent = True
                boarding = departed = None
                continue
            if _CURRENT.search(text) or _TIME_BREAK.search(text):
                noncurrent = False
                boarding = departed = None
            if noncurrent:
                continue
            if _PUBLIC_OR_INSIDE.search(text) or _OTHER_VEHICLE.search(text):
                boarding = departed = None
                continue
            self_scope = vehicle_scope = False
            for part in re.split(r'[，,。！？!?；;：:\n]+|但是|然而|不过|可是|但|却',text):
                clause = part.strip()
                if not clause:
                    continue
                transition = _TRANSITION.search(clause)
                if transition and _affirmed(clause,transition.start(),transition.end()):
                    boarding = departed = None
                    continue
                def evidence():
                    return dict(chapter=n,paragraph=unit['paragraph'],quote=paragraphs[unit['paragraph']-1],
                        action_quote=clause,sequence=sequence)
                board = _SELF_BOARD.search(clause) or _HELP_BOARD.search(clause)
                if not board and self_scope:
                    board = _BARE_BOARD.search(clause)
                if board and _affirmed(clause,board.start(),board.end()):
                    boarding, departed = evidence(), None
                departure = _DEPART.search(clause) or _DRIVER_DEPART.search(clause)
                if not departure and vehicle_scope:
                    departure = _BARE_DEPART.search(clause)
                departure_offset = 0
                if not departure and board and boarding:
                    departure = re.search('^'+_ADV+_AWAY,clause[board.end():])
                    departure_offset = board.end()
                if boarding and departure and _affirmed(clause,departure.start()+departure_offset,departure.end()+departure_offset):
                    departed = evidence()
                approach = _SELF_APPROACH.search(clause) or _HELP_APPROACH.search(clause)
                if not approach and self_scope:
                    approach = _BARE_APPROACH.search(clause)
                if boarding and departed and approach and _affirmed(clause,approach.start(),approach.end()):
                    current = evidence()
                    refs = []
                    for ref in (boarding,departed):
                        public = {k:ref[k] for k in ('chapter','paragraph','quote')}
                        if public not in refs:
                            refs.append(public)
                    found.append(dict(kind='departure_order',chapter=n,paragraph=current['paragraph'],
                        quote=current['quote'],boarding={k:v for k,v in boarding.items() if k!='sequence'},
                        departure={k:v for k,v in departed.items() if k!='sequence'},
                        approach={k:v for k,v in current.items() if k!='sequence'},related_evidence=refs,
                        reason='本人已上车且车辆已驶离，随后又直接走向同一车门；中间没有明确下车、返回或时间切换。'))
                    boarding = departed = None
                self_scope = bool(re.match(r'^(?:我|我们)(?!的)',clause))
                vehicle_scope = bool(_VEHICLE_START.search(clause))
    return found


def conflict_key(row):
    return tuple(row[k]['action_quote'] for k in ('boarding','departure','approach'))


def departure_issues(revision):
    issues = []
    for row in departure_conflicts(revision['chapters']):
        raw = dict(chapter=row['chapter'],paragraph=row['paragraph'],quote=row['quote'],category='因果',
            defect_type='contradiction',certainty='clear',protected=False,scope='paragraph',
            reason=row['reason'],suggestion='核对这一次离场的原文顺序，保留作者指定的完整过程；不补造返回情节。',
            related_evidence=row['related_evidence'],check='departure_order',departure_evidence=row)
        issues.append(dict(raw,id=digest(raw),revision=revision['id'],status='confirmed',origin='machine'))
    return issues
