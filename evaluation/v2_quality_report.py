"""Summarize observed requests without calling models or altering business databases."""
import json
import sqlite3
from collections import Counter
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def report():
    folder=ROOT/'evaluation/v2_quality_acceptance'
    counts=Counter();statuses=Counter();known_tokens=0;missing_usage=0;cases=[]
    for path in sorted(folder.glob('**/.agent_v2/data.sqlite3')):
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
            calls=[json.loads(r[0]) for r in db.execute('SELECT data FROM calls')]
            jobs=[json.loads(r[0]) for r in db.execute('SELECT data FROM jobs')]
            for call in calls:
                counts[call['model']]+=1;statuses[call['status']]+=1
                usage=call.get('response',{}).get('usage',{}).get('total_tokens')
                if usage is None: missing_usage+=1
                else: known_tokens+=usage
            for job in jobs:
                row=db.execute('SELECT data FROM revisions WHERE id=?',(job.get('revision'),)).fetchone()
                revision=json.loads(row[0]) if row else None
                cases.append(dict(path=str(path.parent.parent.relative_to(folder)),status=job['status'],
                    calls=job['budget']['calls'],rounds=job['round'],error=job.get('error'),
                    actual_chars=sum(len(''.join(c['text'].split())) for c in revision['chapters']) if revision else 0))
                if revision and job['status']=='candidate_ready':
                    text='\n\n'.join([revision.get('title',''),revision.get('lead',''),
                        '\n'.join(str(c['number'])+'\n'+'\n'.join(p.strip() for p in c['text'].splitlines() if p.strip()) for c in revision['chapters'])])
                    (path.parent.parent/'评测候选稿.md').write_text(text,encoding='utf-8')
    result=dict(attempts=sum(counts.values()),models=dict(counts),statuses=dict(statuses),
                reported_tokens=known_tokens,attempts_without_reported_usage=missing_usage,
                cost=None,cost_note='未配置可靠单价；失败请求的预留额度不等于实际账单。',cases=cases)
    (folder/'summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':report()
