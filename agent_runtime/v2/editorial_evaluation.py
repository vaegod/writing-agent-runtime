"""Paired V2 review smoke test. Private labels never enter the model request.

One bounded batch, no retries or prose edits. A small synthetic set does not
establish production literary quality. Default mode tests plumbing only.
"""
import argparse
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from .primitives import digest
from .quality import anchored_quote, automatic_issue


def read_cases(path):
    rows = [json.loads(s) for s in Path(path).read_text(encoding='utf-8').splitlines() if s.strip()]
    if len({r['id'] for r in rows}) != len(rows):
        raise ValueError('案例标识重复')
    pairs = {}
    for row in rows:
        pairs.setdefault(row['pair'], []).append(row)
        for e in row['judge_only']['evidence']:
            if not anchored_quote(dict(chapters=row['input']['chapters']), e['chapter'], e['quote']):
                raise ValueError('标准引文未定位到案例原文')
    if any(len(p)!=2 or {r['judge_only']['expected_problem'] for r in p}!={True,False} or
           len({r['split'] for r in p})!=1 for p in pairs.values()):
        raise ValueError('案例必须是同一数据分组中的正常与问题配对')
    return rows


def public_payload(cases):
    return dict(任务='分别审查每个独立小故事，不能把不同故事的情节混在一起。只报告有原文依据的问题，不凑意见。区分角色说法、回忆、旧录像与当天动作、本人卡挂失与法院冻结、协议与登记、疾病诊断与惩罚。只返回紧凑JSON，顶层issues必须含全部16个case_id各一次。每个case_id下issues独立，无问题也必须保留该case_id并返回空issues，绝不能省略正常案例。明确写想起或回忆就是回忆来源，不报告为无回忆标记。引文为当前故事逐字原文，理由不超过60字。',
        独立故事=[dict(case_id=f'c{n:02d}',**case['input']) for n,case in enumerate(cases)],
        问题格式=dict(chapter=1,quote='问题的逐字原文',category='因果/重复/视角',
            defect_type='contradiction/replayed_event/pov_leak/uncertain',certainty='clear/uncertain',
            protected=False,reason='问题的依据',related_evidence=[dict(chapter=2,quote='另一处原文')]),
        JSON_CONTRACT=dict(issues=[dict(case_id=f'c{n:02d}',issues=[]) for n in range(len(cases))]))


def grade(cases, data, live=False):
    rows = data.get('case_reviews', data.get('issues', [])) if isinstance(data,dict) else []
    rows = rows if isinstance(rows,list) else []
    results = []
    for n, case in enumerate(cases):
        matches = [r for r in rows if isinstance(r,dict) and r.get('case_id')==f'c{n:02d}']
        raw = matches[0].get('issues') if len(matches)==1 else None
        valid = isinstance(raw,list) and all(isinstance(i,dict) for i in raw)
        grounded=[]; permitted=[]
        revision=dict(chapters=case['input']['chapters'])
        for issue in raw if valid else []:
            if not anchored_quote(revision,issue.get('chapter'),issue.get('quote')):
                continue
            related = issue.get('related_evidence')
            related = related if isinstance(related, list) else []
            category={'pov_leak':'视角','identity_name':'称谓','replayed_event':'重复','contradiction':'因果'}.get(issue.get('defect_type'),issue.get('category'))
            checked={**issue,'category':category,'related_evidence':[e for e in related if isinstance(e,dict) and anchored_quote(revision,e.get('chapter'),e.get('quote'))]}
            grounded.append(checked)
            if issue.get('certainty')=='clear' and issue.get('protected') is not True and automatic_issue(checked):
                permitted.append(checked)
        expected=case['judge_only']
        hit=any(i.get('category') in expected.get('categories',[expected['category']]) and any(
            i.get('chapter')==e['chapter'] and e['quote'] in i['quote'] for e in expected['evidence']) for i in grounded)
        results.append(dict(id=case['id'],split=case['split'],expected_problem=expected['expected_problem'],
            schema_valid=valid,model_alert=bool(raw) if valid else None,evidence_hit=hit,
            automatic_repair_permitted=bool(permitted),issues=raw if valid else []))
    def stats(selected):
        valid=[r for r in selected if r['schema_valid']]
        normals=[r for r in valid if not r['expected_problem']];problems=[r for r in valid if r['expected_problem']]
        ratio=lambda n,d: round(n/d,4) if live and d else None
        return dict(cases=len(selected),valid_responses=len(valid),errors=len(selected)-len(valid),
            detection_rate=ratio(sum(r['model_alert'] for r in problems),len(problems)),
            false_positive_rate=ratio(sum(r['model_alert'] for r in normals),len(normals)),
            expected_evidence_hit_rate=ratio(sum(r['evidence_hit'] for r in problems),len(problems)),
            normal_auto_repair_rate=ratio(sum(r['automatic_repair_permitted'] for r in normals),len(normals)))
    expected_ids={f'c{n:02d}' for n in range(len(cases))}
    unexpected=sum(not isinstance(r,dict) or r.get('case_id') not in expected_ids for r in rows if isinstance(rows,list))
    return dict(mode='live' if live else 'mock',overall=stats(results),unexpected_cases=unexpected,
        batch_complete=all(r['schema_valid'] for r in results) and not unexpected,
        splits={s:stats([r for r in results if r['split']==s]) for s in ('development','holdout')},results=results,
        limitations=['编码助手编写的16条配对合成片段，不是读者评分或生产准确率。','一次批量调用，错误和缺项保留；引用定位不证明语义判断正确。','mock模式不输出语义准确率。','固定样本用于调试后复测，holdout分组不作为独立盲测或泛化准确率。'])


def run(root, live=False):
    from ..config import load_settings
    from .store import Store
    from .gateway import Gateway, snapshot
    root=Path(root).resolve();path=root/'evaluation/fixtures/v2_story_consistency.jsonl'
    cases=read_cases(path);payload=public_payload(cases);start=time.perf_counter()
    code_hash=digest(Path(__file__).read_text(encoding='utf-8'))
    filter_hash=digest((root/'agent_runtime/v2/quality.py').read_text(encoding='utf-8'))
    output=root/'evaluation/editorial_quality';output.mkdir(parents=True,exist_ok=True)
    usage={};cost=None;model='mock';error=None;calls=0;model_job_id=None
    if live:
        settings=load_settings(root)
        store=Store(output/'runtime') if (output/'runtime').exists() else None
        if store is None:
            (output/'runtime').mkdir();store=Store(output/'runtime')
        settings=replace(settings,workspace_root=store.root)
        gateway=Gateway(store,settings)
        db=sqlite3.connect((root/'.agent_v2/data.sqlite3').as_uri()+'?mode=ro',uri=True)
        row=db.execute("SELECT data FROM settings WHERE id='profiles'").fetchone();db.close()
        profiles=json.loads(row[0]) if row else gateway.defaults()
        model=profiles['editor']['model']
        book=store.create_book('隔离的审稿评测',dict(premise='独立合成案例审稿',chapter_count=16,target_chars=3000))
        job=store.create_job(book['id'],0,'write','仅进行评测，不改稿',
            dict(base_calls=1,hard_calls=1,base_tokens=1000000,hard_tokens=None,hard_cost=None),
            'batch-'+book['id'],snapshot(root,profiles))
        model_job_id=job['id']
        try:
            response=gateway.call(job['id'],'paired-review','review',payload,role='editor',json_mode=True,max_output=6000)
            usage=response.get('usage',{});data,_=gateway.contracts.parse(response,'review',payload)
        except Exception as exc:
            error=type(exc).__name__;data={}
        budget=store.get('jobs',job['id'])['budget'];cost=budget['cost'] if budget['cost_known'] else None;calls=budget['calls']
        store.control(job['id'],'cancel')  # No worker may later turn this isolated probe into a story.
    else:
        data=dict(case_reviews=[dict(case_id=f'c{n:02d}',issues=[]) for n in range(len(cases))])
    report=grade(cases,data,live=live)
    report.update(dataset_hash=digest(path.read_text(encoding='utf-8')),code_hash=code_hash,
        opinion_filter_hash=filter_hash,model_job_id=model_job_id,payload_hash=digest(payload),
        model=model,usage=usage,estimated_cost_rmb=cost,elapsed_seconds=round(time.perf_counter()-start,3),
        model_calls=calls,error=error,labels_sent_to_model=False)
    previous=output/'latest.json'
    if previous.exists():
        old=json.loads(previous.read_text(encoding='utf-8'))
        report['previous_attempts']=[*old.get('previous_attempts',[]),{k:v for k,v in old.items() if k!='previous_attempts'}]
    report['aggregate_model_calls']=calls + sum(p.get('model_calls',0) for p in report.get('previous_attempts',[]))
    previous.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--live',action='store_true');args=parser.parse_args()
    report=run(Path(__file__).parents[2],live=args.live)
    print(json.dumps({k:v for k,v in report.items() if k not in {'results','usage','previous_attempts'}},ensure_ascii=False),flush=True)
