"""Bounded chapter recovery and truthful revision outcomes."""
import re


def chapter_instruction(instruction, number):
    """Filter only explicit numbered chapter clauses; retain all unscoped rules."""
    selected = []
    for line in instruction.splitlines():
        match = re.match(r'\s*(?:\d+[.、]\s*)?第([\d、，,\s至\-—]+)章', line)
        if not match:
            selected.append(line)
            continue
        spec = match[1].strip()
        span = re.fullmatch(r'(\d+)\s*[至\-—]\s*(\d+)', spec)
        chapters = set(range(int(span[1]), int(span[2])+1)) if span else {
            int(n) for n in re.findall(r'\d+', spec)}
        if not chapters or number in chapters:
            selected.append(line)
    return '\n'.join(selected)


def scoped_issues(issues, instruction, number):
    focused = chapter_instruction(instruction, number)
    result = []
    for issue in issues:
        row = dict(issue)
        if row.get('origin') == 'author':
            for key in ('reason', 'suggestion'):
                value = row.get(key, '')
                if value == instruction or value == '作者要求尚未应用：' + instruction:
                    row[key] = focused
        result.append(row)
    return result


def whole_requested(instruction):
    """A ban on a different action does not revoke explicit chapter scope."""
    for clause in re.split(r'[。；\n]', instruction):
        for match in re.finditer(r'(?:允许|要求|请|本次授权)(?:对本章)?整章(?:重写|重组|改写)', clause):
            if not re.search(r'(?:不|不要|不得|不能|禁止|不允许)\s*$', clause[max(0, match.start()-8):match.start()]):
                return True
    return False


def normalize_dialogue_quotes(text):
    """Repair existing, unambiguous mixed pairs; never add a missing delimiter."""
    edits = []
    def close(match):
        body = match[1]
        if not re.search(r'[\u4e00-\u9fff]', body):
            return match[0]
        edits.append(dict(before=match[0], after='“'+body+'”'))
        return '“'+body+'”'
    text = re.sub(r'“([^“”"\n]+)"(?=\s*(?:$|[，。！？；]))', close, text, flags=re.M)
    def opened(match):
        body = match[1]
        if not re.search(r'[\u4e00-\u9fff]', body):
            return match[0]
        edits.append(dict(before=match[0], after='“'+body+'”'))
        return '“'+body+'”'
    text = re.sub(r'(?m)(?<![\w"“”])"([^“”"\n]+)”', opened, text)
    return text, edits


def quote_errors(text):
    stack = []
    errors = 0
    escaped = False
    for char in text:
        if escaped:
            escaped = False
            continue
        if char == '\\':
            escaped = True
        elif char == '“':
            stack.append('”')
        elif char == '”':
            if stack and stack[-1] == '”':
                stack.pop()
            else:
                errors += 1
        elif char == '"':
            if stack and stack[-1] == '"':
                stack.pop()
            else:
                stack.append('"')
    return errors + len(stack)


def failed_chapters(job):
    if job.get('automatic_stop'):
        return []
    scope = job.get('chapter_scope')
    rows = job.get('unapplied_author_requests', []) + job.get('pending_author_requests', []) + list((job.get('failed_repairs') or {}).values())
    blocked = {r['chapter'] for r in (job.get('failed_repairs') or {}).values() if r.get('stalled')}
    return sorted({r['chapter'] for r in rows if r.get('chapter') not in blocked and type(r.get('chapter')) is int and
                   (not scope or r['chapter'] in scope) and
                   (job.get('supplement_attempts') or {}).get(str(r['chapter']), 0) < 1})


def begin_supplement(job, chapters):
    attempts = job.setdefault('supplement_attempts', {})
    for number in chapters:
        attempts[str(number)] = attempts.get(str(number), 0) + 1
    job['supplement_scope'] = chapters
    job['repair_queue'] = chapters
    pending = list(job.get('unapplied_author_requests', [])) + job.get('pending_author_requests', [])
    for item in (job.get('failed_repairs') or {}).values():
        pending.extend(item.get('issues', []))
    by_id = {i['id']:i for i in job.get('issues', [])}
    for issue in pending:
        if issue.get('chapter') in chapters:
            by_id[issue['id']] = dict(issue, status='confirmed')
    job['issues'] = list(by_id.values())
    job['stage'] = 'repair'
    job['notice'] = '正在定向补救第' + '、'.join(map(str, chapters)) + '章；每章最多补救一次。'


def revision_outcome(job):
    rows = []
    stopped = job.get('automatic_stop') or {}
    if stopped.get('requires_review'):
        rows.append(dict(chapter=0, state='unresolved', reason=stopped['reason'],
                         next_action='作者核对候选和未解决问题，再提出明确的定向要求'))
    length=job.get('length_pending')
    if length:
        rows.append(dict(chapter=0,state='unresolved',reason='全文'+str(length['actual_chars'])+'字，未满足当前篇幅要求',
            next_action='在全文范围处理必要剧情或调整篇幅要求，不自动补充无意义内容'))
    for item in job.get('unapplied_author_requests', []):
        rows.append(dict(chapter=item['chapter'], state='unapplied', reason='作者要求尚未成功应用',
                         next_action='定向修改未落实的要求'))
    for item in (job.get('failed_repairs') or {}).values():
        rows.append(dict(chapter=item['chapter'], state='unapplied', reason=item['reason'],
                         next_action='检查保存的修改响应并定向修订'))
    for item in job.get('pending_author_requests', []):
        rows.append(dict(chapter=item['chapter'],state=item.get('check_status','uncertain'),
                         reason='正文已修改，但作者要求尚未验收通过',next_action='逐项核对作者要求及修后原文'))
    report = job.get('quality_report') or {}
    if job.get('workflow')=='review_revise_accept':
        for checked in report.get('adjudications', []):
            if checked.get('disposition')=='uncertain':
                issue=next((i for i in job.get('issues',[]) if i['id']==checked['id']),{})
                rows.append(dict(chapter=issue.get('chapter',0),state='uncertain',
                    reason=checked.get('reason') or '审稿指控仍未核验',next_action='核验当前原文，不能自动通过'))
            elif checked.get('disposition')=='confirmed':
                issue=next((i for i in job.get('issues',[]) if i['id']==checked['id']),{})
                if issue.get('status')=='pending':
                    rows.append(dict(chapter=issue.get('chapter',0),state='unresolved',
                        reason=checked.get('reason') or '缺陷已确证，但尚不满足自动修订条件',
                        next_action='核对修订范围和证据；确证问题不能因未入队而视为通过'))
    scope=job.get('local_review_scope')
    resolved_ids = {v.get('issue_id') for v in report.get('verifications', []) if v.get('status') in {'resolved','dismissed'}}
    pending_author_ids = {i.get('id') for i in job.get('pending_author_requests', [])}
    for issue in job.get('issues', []):
        if scope and issue.get('chapter') not in scope:
            continue
        if issue.get('status') == 'confirmed' and issue.get('id') not in resolved_ids and issue.get('id') not in pending_author_ids:
            rows.append(dict(chapter=issue.get('chapter', 0), state='unresolved',
                reason=issue.get('reason') or '当前版本仍有确认问题', next_action='修复问题并引用修后原文验收'))
    owned_ids={i['id'] for i in job.get('issues',[])} | {i['id'] for i in job.get('verification_targets',[])}
    for item in report.get('verifications', []):
        if scope and (item['chapter'] not in scope or item.get('issue_id') not in owned_ids):
            continue
        if item.get('status') not in {'resolved','dismissed'}:
            rows.append(dict(chapter=item['chapter'], state=item.get('status', 'uncertain'),
                             reason=item.get('reason') or '原问题尚未取得可靠验收依据',
                             next_action='核对原问题及修后原文'))
    for item in report.get('coverage', []):
        if scope and item['chapter'] not in scope:
            continue
        if item.get('pov') != 'pass':
            rows.append(dict(chapter=item['chapter'], state='uncertain',
                             reason=item.get('reason') or '本章仍待复核', next_action='核对本章叙述来源'))
    for item in report.get('dependencies', []):
        if scope and not any(n < item['chapter'] for n in scope):
            continue
        if item.get('status') != 'pass':
            rows.append(dict(chapter=item['chapter'],state='uncertain',
                reason=item.get('reason') or '修改后的前后章节承接仍待复核',next_action='核对受影响章节的承接'))
    for item in job.get('pending_repair_checks', []):
        rows.append(dict(chapter=item['chapter'], state='uncertain', reason=item['reason'],
                         next_action='复核已保存的修改，不视为验收通过'))
    unique = {(r['chapter'], r['state'], r['reason']):r for r in rows}
    rows = sorted(unique.values(), key=lambda r:r['chapter'])
    state = 'incomplete' if any(r['state'] in {'unapplied', 'unresolved'} for r in rows) else 'review_pending' if rows else 'ready'
    return dict(state=state, chapters=sorted({r['chapter'] for r in rows}), details=rows,
                retry_chapters=failed_chapters(job))
