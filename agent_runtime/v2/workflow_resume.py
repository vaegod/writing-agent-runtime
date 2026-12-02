"""Continue a stopped workflow from its saved candidate and review evidence."""
from copy import deepcopy

from .primitives import Conflict, digest
from .repair_policy import revision_outcome
from .workflow_review import adjudicate, audit_findings
from .efficiency import repairable_chapters
from .review_stopping import begin_round


def prepare_continuation(store, db, job, book, budget=None):
    if job.get('workflow') != 'review_revise_accept' or job['status'] not in {'revision_incomplete', 'candidate_ready'}:
        raise Conflict('只可接续已停止的整稿审改验收任务')
    if book['candidate'] != job['revision'] or book['accepted'] == job['revision']:
        raise Conflict('候选已变化或已采纳，不能接续旧任务')
    if store.active(db, book['id']):
        raise Conflict('该作品已有未结束任务')
    revision = store.get('revisions', job['revision'], db)
    report = job.get('quality_report') or {}
    if (report.get('revision') != revision['id'] or report.get('content_hash') != revision['hash']
            or report.get('requirements_hash') != digest(book['brief']) or report.get('plan_hash') != digest(book['plan'])):
        raise Conflict('正文、设定或作者要求已变化，不能接续旧核验记录')
    from .editorial import acceptance_state
    if acceptance_state(book, revision)['state'] == 'passed':
        raise Conflict('当前候选已通过整稿验收，无需接续')
    if budget:
        if (budget.get('hard_calls') is not None and budget['hard_calls']<job['budget']['calls']
                or budget.get('hard_tokens') is not None and budget['hard_tokens']<job['budget']['tokens']):
            raise Conflict('接续预算不能低于已使用的额度')
        if budget.get('hard_cost') is not None and not job['budget'].get('cost_known'):
            raise Conflict('历史费用未知，不能作为零费用接续')
    job.setdefault('workflow_continuations', []).append(dict(
        revision=revision['id'], body_hash=revision['hash'], round=job['round'],
        workflow_result=deepcopy(job.get('workflow_result')),
        revision_result=deepcopy(job.get('revision_result') or revision_outcome(job)),
        budget_used={k:job['budget'].get(k) for k in ('calls', 'tokens', 'cost')}))
    if budget:
        job['budget'].update(budget)
    # Each author-initiated continuation adds at most two repair rounds. It
    # keeps the original budget, input revision, calls and supplement limits.
    job['repair_round_limit'] = job['round'] + 2
    job['round'] += 1
    job.update(status='queued', stage='review', control=None, error=None,
        automatic_stop=None, automatic_round=None,
        continuation_pending=True, repair_queue=[], workflow_phase='pending_verification',
        workflow_result=None, revision_result=None,
        notice='接续已保存候选：先核验剩余意见，再定向修订、复查和整稿验收。')
    book['version'] += 1
    book['review_epoch'] = book.get('review_epoch', 0) + 1
    store.event(db, job['id'], 'workflow_continued', revision=revision['id'],
        round=job['round'], repair_round_limit=job['repair_round_limit'], body_unchanged=True)


def resume_review(engine, state, job, book, revision):
    op = f"{job['id']}:continue:{job['round']}:{revision['id']}"
    if engine.store.operation(op):
        return state
    pending = [i for i in job.get('issues', []) if i.get('status') in {'confirmed', 'pending'}]
    pending.extend(audit_findings(engine,job,book,revision,op))
    judged, checks = adjudicate(engine, job, book, revision, pending, op)
    by_id = {i['id']:i for i in job.get('issues', [])}
    by_id.update({i['id']:i for i in judged})
    issues = list(by_id.values())
    repairs = repairable_chapters(job,book,revision,issues)
    report = deepcopy(job['quality_report'])
    previous = {r['id']:r for r in report.get('adjudications', [])}
    previous.update({r['id']:r for r in checks})
    report['adjudications'] = list(previous.values())

    def commit(db, current, target):
        if current['revision'] != revision['id'] or target['candidate'] != revision['id']:
            raise Conflict('接续核验期间候选已变化')
        current.update(issues=issues, quality_report=report, continuation_pending=False,
            stage='repair' if repairs else 'review', repair_queue=repairs,
            workflow_phase='repair' if repairs else 'review')
        current.setdefault('quality_history', []).append(deepcopy(report))
        if repairs:
            begin_round(current, target, revision)
        dismissed = {r['id'] for r in checks if r.get('valid') and r['disposition'] in {'dismissed', 'advisory'}}
        for key, failed in list(current.get('failed_repairs', {}).items()):
            remaining = [i for i in failed.get('issues', []) if i['id'] not in dismissed]
            if failed.get('issues') and not remaining:
                current['failed_repairs'].pop(key)
            else:
                failed['issues'] = remaining
        target['issues'] = issues
        target['quality_report'] = report
        engine.store.event(db, job['id'], 'saved_workflow_rechecked', repairs=repairs,
            adjudications=checks, body_unchanged=True)
        return dict(repairs=repairs)

    engine.store.node_commit(job['id'], op, commit)
    return state
