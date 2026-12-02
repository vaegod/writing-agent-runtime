"""Bound automatic review cycles without treating a stop as acceptance."""
from copy import deepcopy

from .primitives import Conflict, digest


def contract(job, book):
    from .efficiency import policy_hash
    return digest(dict(instruction=job.get('instruction', ''), brief=book.get('brief'),
        review_mode=job.get('review_mode', 'single'),
        plan=book.get('plan'), snapshot=job.get('snapshot'), policy=policy_hash(),
        scope=job.get('chapter_scope'), local_scope=job.get('local_review_scope'),
        retained=book.get('retained_issues', [])))


def content(revision):
    return digest(dict(title=revision.get('title'), lead=revision.get('lead'),
        complete=revision.get('complete'), chapters=[{k:c.get(k) for k in ('number','text','complete')}
            for c in revision['chapters']]))


def review_basis(job, book, revision):
    # New identities, model wording, round numbers and larger budgets are not evidence.
    # Explicit author continuations are separate bounded runs of the saved job.
    return digest(dict(contract=contract(job, book), content=content(revision),
        facts=revision.get('facts', []), impacts=revision.get('impacts', []),
        continuation=len(job.get('workflow_continuations', []))))


def round_marker(job, book):
    return digest([contract(job, book), job.get('round'), job.get('supplement_attempts', {}),
                   len(job.get('workflow_continuations', []))])


def begin_round(job, book, revision):
    job['automatic_round'] = dict(marker=round_marker(job, book), content=content(revision),
        progress_ops=[r.get('op') for r in job.get('repair_progress', {}).values()],
        metadata_checks=len(job.get('metadata_validations', [])), local_progress=[])
    job.pop('automatic_stop', None)


def note_local_progress(job, number, text, reason):
    cycle = job.get('automatic_round')
    if cycle:
        cycle['local_progress'].append(dict(chapter=number, after_hash=digest(text), reason=reason))


def no_round_progress(job, book, revision):
    if job.get('repair_queue'):
        return False  # Judge a complete round, never abandon its later chapters.
    cycle = job.get('automatic_round') or {}
    if cycle.get('marker') != round_marker(job, book):
        return False
    if cycle['content'] == content(revision):
        return True
    hashes = {c['number']:digest(c['text']) for c in revision['chapters']}
    proven = [r for r in job.get('repair_progress', {}).values()
        if r.get('op') not in cycle['progress_ops'] and r.get('verified_progress')
        and r.get('after_hash') == hashes.get(r.get('chapter'))]
    local = [r for r in cycle['local_progress'] if r['after_hash'] == hashes.get(r['chapter'])]
    metadata = [r for r in job.get('metadata_validations', [])[cycle['metadata_checks']:]
        if r.get('applied') and r.get('after') != r.get('before')]
    first_review = (not cycle.get('reviewed') and any(r.get('needs_first_review')
        and r.get('op') not in cycle['progress_ops'] and r.get('after_hash') == hashes.get(r.get('chapter'))
        for r in job.get('repair_progress', {}).values()))
    return not (proven or local or metadata or first_review)


def finish_round_verification(job, book, revision, verification):
    cycle = job.get('automatic_round') or {}
    if cycle.get('marker') != round_marker(job, book):
        return
    pending = {r.get('issue_id'):r for r in job.get('repair_progress', {}).values()
        if r.get('needs_first_review') and r.get('op') not in cycle['progress_ops']}
    for row in verification:
        progress = pending.get(row['issue_id'])
        chapter = next((c for c in revision['chapters'] if c['number'] == row['chapter']), None)
        if (progress and chapter and row['status'] == 'resolved'
                and progress.get('after_hash') == digest(chapter['text'])):
            note_local_progress(job, row['chapter'], chapter['text'], 'first_review_verified')
    cycle['reviewed'] = True


def remember_review(job, book, revision):
    row = dict(basis=review_basis(job, book, revision), revision=revision['id'], round=job['round'])
    history = job.setdefault('automatic_review_history', [])
    if not any(r['basis'] == row['basis'] for r in history):
        history.append(row)
    job['automatic_review_history'] = history[-16:]


def commit_stop(engine, db, current, target, revision, code):
    reasons = {
        'no_verified_progress':'本轮未取得可核验的修订改善，已停止自动审改；候选和未解决问题保留，等待作者决定。',
        'unchanged_review_basis':'正文、作者要求与核验依据未变化，已停止重复审稿；沿用已有记录，不新增模型请求。',
    }
    reason = reasons[code]
    basis = review_basis(current, target, revision)
    current['automatic_stop'] = dict(code=code, reason=reason, revision=revision['id'],
        basis=basis, round=current['round'], requires_review=True)
    current.update(status='revision_incomplete', stage='finish', repair_queue=[], error=None,
                   notice=reason, continuation_pending=False)
    from .repair_policy import revision_outcome
    current['revision_result'] = revision_outcome(current)
    if current.get('workflow') == 'review_revise_accept':
        from .workflow_review import result
        current['workflow_phase'] = 'finished'
        current['workflow_result'] = result(target, revision, current,
            engine.store.get('revisions', current['workflow_input_revision'], db))
    engine.store.event(db, current['id'], 'automatic_review_stopped', **current['automatic_stop'])
    return dict(stopped=code, body_unchanged=True)


def stop(engine, job, book, revision, code):
    basis = review_basis(job, book, revision)
    def commit(db, current, target):
        if (current['revision'] != revision['id'] or
                (target['candidate'] or target['accepted']) != revision['id'] or
                review_basis(current, target, revision) != basis):
            raise Conflict('停止审改的依据已变化，保留当前候选')
        return commit_stop(engine, db, current, target, revision, code)
    engine.store.node_commit(job['id'], f"{job['id']}:automatic-stop:{code}:{basis}:{job['round']}", commit)


def stop_before_review(engine, job, book, revision):
    if job['kind'] in {'review','compliance','refresh_memory'}:
        return False
    if no_round_progress(job, book, revision):
        stop(engine, job, book, revision, 'no_verified_progress')
        return True
    key = review_basis(job, book, revision)
    if any(r.get('basis') == key for r in job.get('automatic_review_history', [])):
        stop(engine, job, book, revision, 'unchanged_review_basis')
        return True
    return False


def expression_advisory(issue):
    from .quality import advisory_issue
    return (advisory_issue(issue)
        and issue.get('defect_type') not in {'contradiction','pov_leak','identity_name'})


def expression_advisories(issues, revision):
    """One optional suggestion with all original sources, never a repair target."""
    optional = [i for i in issues if i.get('status') not in {'invalid','retained','resolved'}
        and expression_advisory(i)]
    if not optional:
        return issues
    refs = []
    for issue in optional:
        for ref in [dict(chapter=issue['chapter'], paragraph=issue.get('paragraph'), quote=issue['quote']),
                    *issue.get('related_evidence', [])]:
            if ref not in refs:
                refs.append(ref)
    first = optional[0]
    grouped = dict(id=digest(['expression-advisory', refs]), revision=revision['id'],
        chapter=first['chapter'], paragraph=first.get('paragraph'), quote=first['quote'],
        category='语言', defect_type='preference', origin='program', status='dismissed', advisory=True,
        reason='可选表达建议已合并：总结性重复和措辞偏好可在定稿时统一整理一次。',
        suggestion='结合全部引用统一决定是否调整；保留正常呼应，不自动进入下一轮修订。',
        related_evidence=refs[1:], advisory_sources=deepcopy(optional))
    return [i for i in issues if i not in optional] + [grouped]
