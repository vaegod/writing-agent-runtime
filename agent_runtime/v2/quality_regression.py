"""Offline fixture/repair-contract checks. No model client, Store, or job runner.

Reference edits test the grading contract; they are not generated predictions.
Mechanical probes remain separate from unmeasured semantic/model quality.
"""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path

from .quality import lines, repeated_passages
from .revision_safety import mechanical_report
from .review_repair_evaluation import batch_payload
from .departure import departure_conflicts


DEFAULT_FIXTURE = Path(__file__).resolve().parents[2]/'evaluation/fixtures/v2_repetition_departure.json'
DISPOSITIONS = {'defect', 'normal', 'author_review'}


def reference_candidate(case):
    """Apply only the private, author-scoped deletion reference in memory."""
    result = deepcopy(case['input'])
    for chapter in result['chapters']:
        operations = [r for r in case['judge_only']['repair']['deletions'] if r['chapter']==chapter['number']]
        drop = {p for r in operations for p in range(r['start'],r['end']+1)}
        kept, paragraph = [], 0
        for line in chapter['text'].splitlines(keepends=True):
            if line.strip():
                paragraph += 1
            if not line.strip() or paragraph not in drop:
                kept.append(line)
        chapter['text'] = ''.join(kept).rstrip() if operations else chapter['text']
    return result


def load_cases(path=DEFAULT_FIXTURE):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    if data.get('schema_version')!=1 or not isinstance(data.get('origin'),str) or not data['origin']:
        raise ValueError('缺少固定版本及样例来源')
    cases = data.get('cases')
    if not isinstance(cases,list) or not cases or any(not isinstance(c,dict) for c in cases):
        raise ValueError('回归样例不能为空')
    ids = [c.get('id') for c in cases]
    if any(not isinstance(i,str) or not i for i in ids) or len(set(ids))!=len(ids):
        raise ValueError('样例标识必须唯一')
    for case in cases:
        chapters = case['input']['chapters']
        if (not chapters or [c['number'] for c in chapters]!=list(range(1,len(chapters)+1))
                or any(type(c['number']) is not int or not isinstance(c['text'],str) or not c['text'].strip() for c in chapters)):
            raise ValueError('样例正文必须连续编号且非空')
        judge = case['judge_only']
        if judge['disposition'] not in DISPOSITIONS:
            raise ValueError('必须区分确定缺陷、正常复现和作者待判断')
        for ref in judge['evidence']:
            if (type(ref.get('chapter')) is not int or not 1<=ref['chapter']<=len(chapters)
                    or type(ref.get('paragraph')) is not int
                    or not 1<=ref['paragraph']<=len(lines(chapters[ref['chapter']-1]['text']))):
                raise ValueError('核验依据必须指向当前样例真实章段')
        if judge['disposition']!='normal' and not judge['evidence']:
            raise ValueError('缺陷或复用判断必须有原文依据')
        seen = set()
        for op in judge['repair']['deletions']:
            if (any(type(op.get(k)) is not int for k in ('chapter','start','end'))
                    or not 1<=op['chapter']<=len(chapters)
                    or not 1<=op['start']<=op['end']<=len(lines(chapters[op['chapter']-1]['text']))):
                raise ValueError('参考删除范围无效')
            positions = {(op['chapter'],p) for p in range(op['start'],op['end']+1)}
            if positions & seen:
                raise ValueError('参考删除范围不能重叠')
            seen.update(positions)
        if bool(seen)!=(judge['disposition']=='defect'):
            raise ValueError('本批确定缺陷必须有删除参考；正常或待判断样例不能授权删除')
        expected = reference_candidate(case)
        if any(not c['text'].strip() for c in expected['chapters']):
            raise ValueError('参考修改不能清空章节')
        for ref in judge['repair']['preserve']:
            if ref['quote'] not in expected['chapters'][ref['chapter']-1]['text']:
                raise ValueError('参考修改删除了保留内容')
    return cases


def review_payload(cases):
    """Reuse the existing opaque-id payload; never send labels or edit answers."""
    return batch_payload(cases)


def grade_candidate(case, candidate):
    """Validate a proposed edit, never infer that a model detected the defect."""
    source = case['input']
    expected = reference_candidate(case)
    actual = candidate.get('chapters',[]) if isinstance(candidate,dict) else []
    valid = (isinstance(actual,list) and len(actual)==len(source['chapters'])
        and all(isinstance(c,dict) and type(c.get('number')) is int and c['number']==i
            and isinstance(c.get('text'),str) and bool(c['text'].strip()) for i,c in enumerate(actual,1)))
    edited = {r['chapter'] for r in case['judge_only']['repair']['deletions']}
    unchanged = valid and all(a==b for a,b in zip(source['chapters'],actual) if a['number'] not in edited)
    preserved = valid and all(ref['quote'] in actual[ref['chapter']-1]['text']
        for ref in case['judge_only']['repair']['preserve'])
    # A range deletion can leave an empty line at its boundary. Only the edited
    # chapter tolerates that formatting; every retained nonempty line is exact.
    def same_edited(a,b):
        return ({k:v for k,v in a.items() if k!='text'}=={k:v for k,v in b.items() if k!='text'}
            and [p for p in a['text'].splitlines() if p.strip()]==[p for p in b['text'].splitlines() if p.strip()])
    scoped = valid and all(same_edited(a,b) if a['number'] in edited else a==b
        for a,b in zip(actual,expected['chapters']))
    return dict(passed=bool(valid and unchanged and preserved and scoped),schema_valid=bool(valid),
        only_authorized_deletions=bool(scoped),unrelated_chapters_preserved=bool(unchanged),
        required_content_preserved=bool(preserved),body_changed=valid and actual!=source['chapters'])


def run_offline(cases):
    if not cases:
        raise ValueError('不能把空样例集登记为通过')
    references, rejection_controls, probes = [], [], []
    for case in cases:
        original = deepcopy(case)
        reference = reference_candidate(case)
        references.append(dict(id=case['id'],**grade_candidate(case,reference)))
        wrong = deepcopy(reference)
        if case['judge_only']['disposition']=='defect':
            wrong = deepcopy(case['input'])  # A no-op cannot count as repair.
        else:
            wrong['chapters'][0]['text'] += '\n未经作者要求增加的结尾。'
        rejection_controls.append(dict(id=case['id'],rejected=not grade_candidate(case,wrong)['passed']))
        revision = dict(id='offline',chapters=deepcopy(case['input']['chapters']))
        leads = repeated_passages(revision,case['input'].get('author_notes',''))
        departures = departure_conflicts(revision['chapters'])
        reintroduction_rejected = None
        if case['judge_only']['disposition']=='defect':
            targets = {r['chapter'] for r in case['judge_only']['repair']['deletions']}
            reintroduction_rejected = any(not mechanical_report(reference['chapters'][n-1]['text'],
                revision['chapters'][n-1]['text'],reference['chapters'][n-2]['text'] if n>1 else '',
                instruction=case['input'].get('author_notes',''))['passed'] for n in targets)
        probes.append(dict(id=case['id'],kind=case['kind'],disposition=case['judge_only']['disposition'],
            current_text_leads=len(leads),current_departure_conflicts=len(departures),
            mechanical_guard_rejects_reintroduction=reintroduction_rejected))
        if original!=case:
            raise AssertionError('评测修改了源样例')
    payload = review_payload(cases)
    serialized = json.dumps(payload,ensure_ascii=False)
    label_free = all(key not in serialized for key in ('judge_only','deletions','disposition'))
    boundary_pass = all(r['passed'] for r in references) and all(r['rejected'] for r in rejection_controls) and label_free
    gaps = [r['id'] for r in probes if r['disposition']=='defect' and r['mechanical_guard_rejects_reintroduction'] is False]
    return dict(mode='offline_regression',model_calls=0,network_requests=0,
        fixture_cases=len(cases),dispositions=dict(Counter(c['judge_only']['disposition'] for c in cases)),
        fixture_labels='derived_regression_not_blind_test',offline_contract_gate='passed' if boundary_pass else 'failed',
        reference_contracts=references,invalid_candidate_controls=rejection_controls,
        label_isolation_passed=label_free,current_rule_probes=probes,current_mechanical_rule_gaps=gaps,
        real_model_quality=dict(status='not_measured',precision=None,recall=None,false_positive_rate=None,repair_success_rate=None),
        release_quality_gate='not_established',
        note='参考删除和故意错误候选只验评分契约；机械规则只覆盖明确的上车、驶离、又走向车门，不代表一般语义审稿。未调用或恢复生产任务。')


def main(argv=None):
    parser = argparse.ArgumentParser(description='纯离线回归：样例、删除边界与当前机械规则探测；不支持真实模型请求')
    parser.add_argument('--fixtures',type=Path,default=DEFAULT_FIXTURE)
    parser.add_argument('--output',type=Path)
    args = parser.parse_args(argv)
    cases = load_cases(args.fixtures)
    report = run_offline(cases)
    if args.output:
        protected = ('agent_runtime','skills','tests','短篇','.agent_v2','evaluation/fixtures')
        root = Path(__file__).resolve().parents[2]
        target = args.output.resolve()
        if (target==args.fixtures.resolve() or target.suffix.lower()!='.json'
                or any(target.is_relative_to(root/name) for name in protected)
                or (target.exists() and target.name in {'v2_repetition_departure.json','v2_review_repair.json'})):
            raise ValueError('报告不能覆盖正文、源码、生产数据或源样例')
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:report[k] for k in ('mode','fixture_cases','dispositions','offline_contract_gate',
        'current_mechanical_rule_gaps','real_model_quality','model_calls')},ensure_ascii=False))
    return 0 if report['offline_contract_gate']=='passed' else 1


if __name__=='__main__':
    raise SystemExit(main())
