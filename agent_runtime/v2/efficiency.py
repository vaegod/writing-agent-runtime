"""Request compaction and evidence-bound reuse/progress bookkeeping."""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

from .primitives import digest


def _numbered_copy(text, rows, key):
    if not isinstance(text, str) or not isinstance(rows, list) or not rows:
        return False
    return (all(isinstance(r, dict) and type(r.get(key)) is int and r[key] == n
                and isinstance(r.get('text'), str) for n, r in enumerate(rows, 1))
            and [p.strip() for p in text.splitlines() if p.strip()] == [r['text'] for r in rows])


def compact_payload(task, payload):
    """Keep one numbered prose copy; the original payload still validates edits."""
    result = deepcopy(payload)
    if task == 'repair':
        chapter = result.get('当前章节')
        if isinstance(chapter, dict) and _numbered_copy(chapter.get('text'), result.get('当前段落定位'), 'paragraph'):
            chapter.pop('text')
    elif task == 'repair_check' and _numbered_copy(result.get('修改后'), result.get('修改后段落'), 'id'):
        result.pop('修改后')
    return result


@lru_cache(maxsize=1)
def policy_hash():
    base = Path(__file__).parent
    return digest([p.read_text(encoding='utf-8') for p in
                   (base/'efficiency.py', base/'quality.py', base/'workflow_review.py', base/'prompting.py',
                    base/'repetition.py', base/'revision_safety.py', base/'departure.py', base/'review_stopping.py',
                    base/'repair_policy.py', base/'lifecycle.py', base/'workflow_resume.py',
                    base/'stages/review.py', base/'stages/revision.py',base/'stages/extraction.py',
                    base/'edit_impact.py',base/'story.py',base/'review_committee.py')])


def basis(job, book, revision, number):
    """Conservatively invalidate on any earlier prose, brief, plan, or policy edit."""
    snap = job.get('snapshot', {})
    return digest(dict(schema=1, policy=policy_hash(), review_mode=job.get('review_mode', 'single'),
        brief=book.get('brief'), plan=book.get('plan'),
        instruction=job.get('instruction', ''), profiles=snap.get('profiles'),
        sources={k:v.get('hash') for k,v in snap.get('files', {}).items()},
        prefix=[dict(number=c['number'], text=c['text']) for c in revision['chapters'] if c['number'] <= number],
        title=revision.get('title'), lead=revision.get('lead')))


def cached_chapter_checks(job, book, revision, excluded=()):
    cached = job.get('review_reuse', {}).get('pov', {})
    output = []
    for chapter in revision['chapters']:
        n = chapter['number']
        row = cached.get(str(n), {})
        if n not in excluded and row.get('basis') == basis(job, book, revision, n):
            output.append(deepcopy(row['check']))
    return output


def remember_chapter_checks(job, book, revision, data, coverage, issues):
    from .quality import coverage_report
    result = deepcopy(job.get('review_reuse', {}))
    cached = result.setdefault('pov', {})
    for row in coverage:
        n = row['chapter']
        checks = [c for c in data.get('chapter_checks', []) if isinstance(c, dict) and c.get('chapter') == n]
        actionable = any(i.get('chapter') == n and i.get('category') in {'视角', '称谓'}
                         and i.get('status') not in {'invalid','dismissed','retained','resolved'} for i in issues)
        verified = coverage_report(revision, dict(chapter_checks=checks), [], require_segments=True,
            first_person=book.get('brief', {}).get('pov', '第一人称') in {'第一人称','first_person'})
        raw_pass = any(c['chapter'] == n and c['pov'] == 'pass' for c in verified)
        if row.get('pov') == 'pass' and len(checks) == 1 and raw_pass and not actionable:
            cached[str(n)] = dict(basis=basis(job, book, revision, n), check=deepcopy(checks[0]),
                                  source_revision=revision['id'])
    return result


def decision_key(job, book, revision, issue):
    numbers = [issue.get('chapter', 0)] + [e.get('chapter', 0) for e in issue.get('related_evidence', []) if isinstance(e, dict)]
    end = max((n for n in numbers if type(n) is int), default=0)
    if issue.get('chapter') == 0 or end == 0:
        end = max((c['number'] for c in revision['chapters']), default=0)
    public = {k:issue.get(k) for k in ('chapter','target','quote','paragraph','paragraph_end','category',
                                      'defect_type','reason','suggestion','related_evidence','protected')}
    return digest([basis(job, book, revision, end), public])


def progress_key(job, book, issue):
    # Model paraphrases of a reason do not grant another attempt at the same evidence.
    requirement = issue.get('reason') if issue.get('origin') == 'author' else None
    if isinstance(requirement, str):
        requirement = requirement.removeprefix('作者要求尚未应用：')
    return digest(dict(chapter=issue.get('chapter'), category=issue.get('category'),
        defect_type=issue.get('defect_type'), quote=issue.get('quote'),
        related=issue.get('related_evidence'), origin=issue.get('origin'),
        author_requirement=requirement,
        instruction=job.get('instruction'), brief=book.get('brief'), plan=book.get('plan')))


def stalled(job, book, revision, issue):
    row = job.get('repair_progress', {}).get(progress_key(job, book, issue), {})
    chapter = next((c for c in revision['chapters'] if c['number'] == issue.get('chapter')), None)
    return bool(chapter and row.get('failures', 0) >= 2 and row.get('after_hash') == digest(chapter['text']))


def repairable_chapters(job, book, revision, issues):
    return sorted({i['chapter'] for i in issues if i.get('status') == 'confirmed' and not stalled(job, book, revision, i)})


def record_progress(job, book, before, after, issues, applied, validation, op):
    progress = job.setdefault('repair_progress', {})
    checks = (validation or {}).get('effective_issue_checks', (validation or {}).get('issue_checks', []))
    seen = set()
    for issue in issues:
        key = progress_key(job, book, issue)
        if key in seen:
            continue
        seen.add(key)
        previous = progress.get(key, {})
        if previous.get('op') == op:
            continue
        consecutive = previous.get('failures', 0) if previous.get('after_hash') == digest(before) else 0
        resolved = any(c.get('issue_id') == issue['id'] and c.get('status') == 'resolved'
                       and c.get('preserved') is True and c.get('no_regression') is not False
                       and isinstance(c.get('quote'), str) and c['quote'] and c['quote'] in after for c in checks)
        target = issue.get('repair_target_chars')
        if issue.get('category') == '篇幅' and type(target) is int:
            count = lambda text: len(''.join(text.split()))
            resolved = abs(count(after)-target) < abs(count(before)-target)
        progress[key] = dict(chapter=issue['chapter'], failures=0 if applied and resolved else consecutive+1,
            before_hash=digest(before), after_hash=digest(after if applied else before),
            op=op, applied=applied, verified_progress=bool(applied and resolved), issue_id=issue['id'],
            needs_first_review=bool(applied and validation is None))
    if len(progress) > 256:
        job['repair_progress'] = dict(list(progress.items())[-256:])


def cost_breakdown(calls, profiles):
    """Reported usage is separate from reservations; neither is a wallet receipt."""
    settled = reserved = 0.0
    unknown = pending = 0
    for call in calls:
        usage = call.get('usage') or {}
        profile = profiles.get(call.get('role'), {})
        pi, po = profile.get('input_price'), profile.get('output_price')
        reported = all(type(usage.get(k)) in {int,float} and usage[k] >= 0
                       for k in ('prompt_tokens','completion_tokens','total_tokens'))
        if call.get('status') == 'done' and reported and pi is not None and po is not None:
            settled += (usage.get('prompt_tokens', 0)*pi + usage.get('completion_tokens', 0)*po)/1e6
        else:
            amount = call.get('reserved_cost')
            if amount is not None:
                reserved += amount
            unknown += call.get('status') != 'pending'
            pending += call.get('status') == 'pending'
    return dict(usage_priced_rmb=round(settled, 9), reserved_rmb=round(reserved, 9),
                unknown_requests=unknown, pending_requests=pending, wallet_verified=False)
