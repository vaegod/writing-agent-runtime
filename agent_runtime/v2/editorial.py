"""Version-bound editorial acceptance; evidence anchors do not prove semantics."""
import math
import re
from .primitives import digest
from .quality import anchored_quote, lines

DIMENSIONS = {'progression', 'continuity', 'evidence', 'reality', 'title_ending', 'language'}


def manuscript_problems(book, revision, check_length=True):
    """Full-manuscript prerequisites, independent of an editor's pass label."""
    problems = []
    brief = book.get('brief') or {}
    count = brief.get('chapter_count')
    chapters = revision.get('chapters') or []
    numbers = [c.get('number') for c in chapters]
    if type(count) is not int or count < 1 or any(type(n) is not int for n in numbers) or numbers != list(range(1, count + 1)):
        problems.append('正文章节必须按顺序覆盖计划中的全部章节')
    if revision.get('complete') is not True or any(c.get('complete') is not True or
            not isinstance(c.get('text'), str) or not c['text'].strip() for c in chapters) or not chapters:
        problems.append('正文仍有空白或未完成章节')
    if problems:
        return problems
    from .control import chars, chapter_limits
    total = sum(chars(c['text']) for c in chapters)
    target = brief.get('target_chars')
    tolerance = brief.get('length_tolerance', .1)
    if type(target) is not int or target <= 0 or not isinstance(tolerance, (int, float)) or not math.isfinite(tolerance) or not 0 <= tolerance <= .5:
        return ['篇幅要求缺失或无效']
    maximum = brief.get('max_total_chars', math.floor(target * (1 + tolerance)))
    if maximum is None:
        maximum = math.floor(target * (1 + tolerance))
    if not check_length and brief.get('max_total_chars') is None:
        maximum = None
    if maximum is not None and (type(maximum) is not int or maximum <= 0 or total > maximum):
        problems.append('正文超过全文上限或上限无效')
    if check_length and total < math.ceil(target * (1 - tolerance)):
        problems.append('正文低于当前允许的目标范围')
    minimum, maximum_chapter = chapter_limits(brief)
    if minimum is not None and any(not minimum <= chars(c['text']) <= maximum_chapter for c in chapters):
        problems.append('正文不满足作者明确设置的单章字数范围')
    return problems


def plan_problems(plan, brief):
    """A declaration needs explicit support locations, including for older plans."""
    count = brief.get('chapter_count')
    if not isinstance(plan, dict) or type(count) is not int:
        return ['缺少有效大纲']
    chapters = plan.get('chapters', [])
    if not isinstance(chapters, list) or len(chapters) != count or any(
            not isinstance(c, dict) or type(c.get('number')) is not int or c.get('number') != n or not str(c.get('goal', '')).strip()
            for n, c in enumerate(chapters, 1)):
        return ['大纲必须逐章对应计划中的全部章节']
    checks = plan.get('causal_checks')
    if not isinstance(checks, list) or not checks:
        return ['大纲缺少核心结果的前提检查，不能将缺项视作通过']
    problems = []
    for check in checks:
        if not isinstance(check, dict) or check.get('status') != 'supported' or any(
                not isinstance(check.get(k), str) or not check[k].strip()
                for k in ('outcome', 'subject', 'prerequisites')):
            problems.append('核心结果的承担人物或必要前提尚未得到支持')
            continue
        locations = check.get('established_chapters')
        if locations is None:
            text = check.get('established_by')
            locations = [int(n) for n in re.findall(r'\d+', text)] if isinstance(text, str) else []
        if not isinstance(locations, list) or not locations or any(type(n) is not int or not 1 <= n <= count for n in locations):
            problems.append('核心结果缺少有效的建立章节')
    return list(dict.fromkeys(problems))


def review_targets(book):
    rows = {i['id']: i for i in [*book.get('editorial_targets', []),
            *book.get('review_requirements', []), *book.get('issues', [])]}
    return [rows[key] for key in sorted(rows)]


def acceptance_binding(book, revision):
    report = book.get('quality_report')
    # Reports explicitly tied to another version remain historical evidence.
    current_review = report if isinstance(report, dict) and report.get('revision') == revision['id'] else None
    return dict(schema_version=2, revision=revision['id'], content_hash=revision['hash'], body_hash=digest(revision['chapters']),
        requirements_hash=digest(book['brief']), plan_hash=digest(book.get('plan')),
        metadata_hash=digest([revision.get('title'), revision.get('lead')]),
        issues_hash=digest(book.get('issues', [])), targets_hash=digest(review_targets(book)),
        review_hash=digest(current_review), review_epoch=book.get('review_epoch', 0))


def progression_context(revision, before=None):
    """Keep direct source excerpts even when extraction misses an event."""
    result = []
    from .continuity import source_index
    index = source_index(revision)
    count = max(1, len(revision.get('chapters', [])))
    allowance = max(40, 6000 // count)
    for chapter in revision.get('chapters', []):
        if before is not None and chapter['number'] >= before:
            continue
        paragraphs = lines(chapter['text'])
        # The end includes choices and consequences, not just an extracted label.
        result.append(dict(chapter=chapter['number'],
            opening='\n'.join(paragraphs[:2])[:min(80, allowance // 6)],
            ending='\n'.join(paragraphs[-8:])[-min(180, allowance // 3):],
            anchors=[{k:(r['quote'][:max(1, allowance // 8)] if k=='quote' else r[k])
                      for k in ('paragraph', 'quote', 'kinds', 'semantic_status')}
                     for r in index if r['chapter'] == chapter['number']][:4],
            source_note='仅为当前原文线索；人物说法、回忆、计划和否定句不能直接当成已发生事实'))
    return result


def acceptance_state(book, revision):
    report = book.get('editorial_acceptance') or {}
    binding = acceptance_binding(book, revision)
    problems = manuscript_problems(book, revision) + plan_problems(book.get('plan'), book['brief'])
    if problems:
        return dict(state='blocked', reason='；'.join(problems), **binding)
    if any(report.get(k) != v for k, v in binding.items()):
        return dict(state='pending', reason='当前正文、大纲或标题导语尚未完成对应的整稿验收', **binding)
    return {**binding, 'state': report['state'], 'reviewer': report['reviewer'], 'origin':report.get('origin'),
            'reason': report.get('summary', ''), 'scope': report['scope']}


def checked_audit(book, revision, audit):
    """Require every chapter and editorial dimension, with current exact evidence."""
    problems = manuscript_problems(book, revision) + plan_problems(book.get('plan'), book['brief'])
    if problems:
        raise ValueError('不能验收为整稿：' + '；'.join(problems))
    checks = audit.get('chapters', [])
    numbers = [row.get('chapter') for row in checks]
    expected = list(range(1, book['brief']['chapter_count'] + 1))
    if any(type(n) is not int for n in numbers) or sorted(numbers) != expected or len(set(numbers)) != len(numbers):
        raise ValueError('整稿验收必须逐章覆盖当前正文一次')
    dimensions = audit.get('dimensions', [])
    if len(dimensions) != len(DIMENSIONS) or {r.get('name') for r in dimensions} != DIMENSIONS:
        raise ValueError('验收缺少事件推进、连续性、证据、现实逻辑、标题结局或语言检查')
    for row in [*checks, *dimensions]:
        if row.get('status') not in {'pass', 'needs_change', 'uncertain'} or not str(row.get('reason', '')).strip():
            raise ValueError('每项验收必须有状态和判断依据')
        evidence = row.get('evidence', [])
        if not evidence:
            raise ValueError('每项验收必须引用当前版本原文')
        for item in evidence:
            n, quote = item.get('chapter'), item.get('quote')
            if n == 0:
                valid = isinstance(quote, str) and bool(quote) and any(
                    quote in revision.get(field, '') for field in ('title', 'lead'))
            else:
                valid = bool(anchored_quote(revision, n, quote))
            if not valid:
                raise ValueError('验收引文未唯一定位到当前版本')
        if 'chapter' in row and not any(e.get('chapter') == row['chapter'] for e in evidence):
            raise ValueError('章节验收必须引用本章原文')
    targets = review_targets(book)
    decisions = audit.get('issue_decisions', [])
    if len(decisions) != len(targets) or {i.get('id') for i in decisions} != {i['id'] for i in targets}:
        raise ValueError('必须逐项处理此次修订前的审稿意见，不能遗漏或重复')
    for decision in decisions:
        if decision.get('status') not in {'resolved', 'dismissed', 'retained', 'needs_change', 'uncertain'} or not str(decision.get('reason', '')).strip():
            raise ValueError('原问题处理结论缺少状态或依据')
        evidence = decision.get('evidence') or {}
        if not anchored_quote(revision, evidence.get('chapter'), evidence.get('quote')):
            raise ValueError('原问题处理结论须引用修后当前正文')
    statuses = [r['status'] for r in [*checks, *dimensions, *decisions]]
    state = 'blocked' if 'needs_change' in statuses else 'pending' if any(s in statuses for s in ('uncertain', 'retained')) else 'passed'
    return dict(**acceptance_binding(book, revision),
        state=state, reviewer=audit['reviewer'], origin='assisted_editorial_review',
        summary=audit['summary'], scope=expected, chapters=checks, dimensions=dimensions,
        issue_decisions=decisions, boundary='编辑语义判断，非模型保证、平台过审或发布授权')


def automatic_audit(book, revision, data, outcome):
    """Use the same strict acceptance contract for a model's full review."""
    audit = data.get('manuscript_audit')
    if not isinstance(audit, dict):
        return None
    if outcome.get('state') != 'ready':
        return None
    report = book.get('quality_report') or {}
    if report.get('revision') != revision['id'] or len(report.get('coverage', [])) != len(revision['chapters']) or any(
            row.get('pov') != 'pass' for row in report.get('coverage', [])):
        return None
    from copy import deepcopy
    prepared = deepcopy(audit)
    prepared['reviewer'] = '系统整稿审稿模型'
    decisions = {r.get('id'): r for r in prepared.get('issue_decisions', []) if isinstance(r, dict)}
    verified = {r['issue_id']: r for r in report.get('verifications', [])}
    for target in review_targets(book):
        if target['id'] in decisions:
            continue
        check = verified.get(target['id'])
        if check and check['status'] in {'resolved', 'dismissed'}:
            decisions[target['id']] = dict(id=target['id'], status=check['status'],
                reason=check['reason'], evidence=dict(chapter=check['chapter'], quote=check['quote']))
        else:
            return None
    prepared['issue_decisions'] = list(decisions.values())
    try:
        result = checked_audit(book, revision, prepared)
    except (ValueError, TypeError, KeyError):
        return None
    return {**result, 'origin': 'automatic_manuscript_review',
            'boundary': '当前版本的模型整稿验收；采纳和发布仍由作者决定'}
