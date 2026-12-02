"""Conservative literal-copy leads; never delete prose or infer narrative intent."""
import re


_CUES = re.compile(
    r'一遍又一遍|一次又一次|(?:反复|一再|不停|不断)(?:地)?(?:念|说|喊|唱|背|读|重复)|'
    r'(?:刻意|故意|有意).{0,8}(?:重复|复现|复沓|强调)|副歌|口号|排比|回环|复沓|回声|'
    r'(?:时间|时光).{0,6}(?:循环|倒流|重置)|循环(?:里|中)|梦里|梦中|回忆|想起')
_PERMISSION = re.compile(r'(?:允许|需要|保留|采用|使用|要求).{0,24}(?:重复|复现|复沓|排比|回环)|(?:刻意|故意|有意)重复')
_NEGATIVE = re.compile(r'不|没|未|禁止|避免|拒绝|无需|无须|取消|删除|去掉')
_EMPHASIS = re.compile(r'^(?:我|我们|他|她|他们|她们)?(?:还是|始终|一直|仍然|仍)?(?:没有|没|不|绝不|不能|不会|要|必须|一定)')
_QUOTES = re.compile(r'“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"[^"]*"')


def author_repeat_policy(instruction, quote):
    """Return explicit allow/forbid/unspecified, scoped to quoted prose."""
    for unit in reversed(sentence_units(instruction)):
        quotations = {}
        def mask(match):
            key = '@@'+str(len(quotations))+'@@'
            quotations[key] = match[0][1:-1]
            return key
        meaning = _QUOTES.sub(mask, unit['quote'])
        for clause in reversed(re.split(r'[，,]', meaning)):
            targets = [q for key,q in quotations.items() if key in clause]
            if not targets and len(quotations) == 1:
                targets = list(quotations.values())
            if targets and not any(q in quote or quote.rstrip('。！？!?；;') in q for q in targets):
                continue
            if quotations and not targets:
                continue
            if re.search(r'(?:不要|不得|禁止)(?:删除|删去|去掉).{0,16}(?:重复|复现|副歌)', clause):
                return True
            if re.search(r'(?:不允许|不准|不得|不要|禁止|避免|删除|删去|去掉|不保留|无需保留).{0,16}(?:重复|复现|副歌)', clause):
                return False
            match = _PERMISSION.search(clause)
            if match and not _NEGATIVE.search(clause[:match.end()]):
                return True
    return None


def deliberate_repeat(text, quote, instruction='', start=None, end=None):
    policy = author_repeat_policy(instruction, quote)
    if policy is not None:
        return policy
    # Spoken quotations and their short speaker tags are not copied narration.
    rest = _QUOTES.sub('', quote)
    if '\n' not in quote and rest != quote and len(re.sub(r'\W', '', rest)) <= 8:
        return True
    if '\n' not in quote and _EMPHASIS.search(quote):
        return True
    if start is None:
        positions = list(re.finditer(re.escape(quote), text)) if quote else []
        if not positions:
            return False
        start, end = positions[0].start(), positions[-1].end()
    # Only cues immediately outside this run count, not a remote scene's intent.
    before = text[max(0, start-100):start]
    after = text[end:end+100]
    context = before + '\n' + quote + '\n' + after
    return any(not re.search(r'(?:不是|并非|并不是|不要|不应|不得|禁止|避免).{0,8}$', context[:m.start()])
        for m in _CUES.finditer(context))


def sentence_units(text):
    """Keep nonempty paragraph ids and offsets, including multiline quotations."""
    units, stack, paragraph = [], [], 0
    pairs = {'“':'”', '‘':'’', '「':'」', '『':'』', '"':'"'}
    for line in re.finditer(r'[^\r\n]+', text):
        # Blank/whitespace-only lines do not occupy the workbench's paragraph ids.
        if not line[0].strip():
            continue
        paragraph += 1
        begin, quoted = 0, bool(stack)
        for i, char in enumerate(line[0]):
            if stack and char == stack[-1]:
                stack.pop()
            elif char in pairs:
                stack.append(pairs[char])
                quoted = True
            decimal = char == '.' and i > 0 and i+1 < len(line[0]) and line[0][i-1].isdigit() and line[0][i+1].isdigit()
            if char in '。！？!?；;.' and not stack and not decimal:
                part = line[0][begin:i+1]
                if part.strip():
                    units.append(dict(quote=part.strip(), paragraph=paragraph,
                        start=line.start()+begin+len(part)-len(part.lstrip()), end=line.start()+i+1, quoted=quoted))
                begin, quoted = i+1, False
        part = line[0][begin:]
        if part.strip():
            units.append(dict(quote=part.strip(), paragraph=paragraph,
                start=line.start()+begin+len(part)-len(part.lstrip()), end=line.end(), quoted=quoted or bool(stack)))
    return units


def adjacent_copies(text, instruction=''):
    """Return exact adjacent narration runs with distinct original positions.

    Dialogue, short exclamations, modal emphasis, and explicit recurrences stay
    out of this mechanical veto. Ambiguous semantic repetition needs review.
    """
    units, found, i = sentence_units(text), [], 0
    while i < len(units):
        unit = units[i]
        end = i+1
        while end < len(units) and units[end]['quote'] == unit['quote']:
            end += 1
        quote = unit['quote']
        compact = re.sub(r'\W', '', quote)
        run = units[i:end]
        if (len(run) > 1 and len(compact) >= 4 and len(set(compact)) > 2
                and not any(u['quoted'] for u in run) and not _EMPHASIS.search(quote)
                and not deliberate_repeat(text, quote, instruction, unit['start'], run[-1]['end'])):
            found.append(dict(quote=quote, paragraph=run[1]['paragraph'],
                occurrences=[{k:u[k] for k in ('paragraph','start','end')} for u in run]))
        i = end
    return found
