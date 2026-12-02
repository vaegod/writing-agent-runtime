"""Bounded real-model acceptance suite. Manuscripts are isolated from the user's book."""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from langgraph.checkpoint.sqlite import SqliteSaver
from agent_runtime.config import load_settings
from agent_runtime.v2.store import Store, encode
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.worker import tick
from agent_runtime.v2.migrate import migrate


def run(resume=None):
    settings=load_settings(ROOT)
    target=Path(resume) if resume else ROOT/'evaluation'/'v2_runs'/time.strftime('%Y%m%d_%H%M%S')
    target.mkdir(parents=True,exist_ok=True)
    shutil.copytree(ROOT/'skills',target/'skills',dirs_exist_ok=True)
    for name in ('本机规则.md','投稿指南_腾讯文档_清洗版.md'):
        shutil.copy(ROOT/name,target/name)
    (target/'短篇').mkdir(exist_ok=True)
    store=Store(target)
    gateway=Gateway(store,settings)
    profiles=gateway.defaults()
    # Only existing configured model and credentials; no new provider accounts.
    snap=snapshot(target,profiles)
    cases=[('世情三章','社区旧书摊搬迁，我和母亲在整理一本旧账册时，决定怎样处理一笔多年前的人情债。结局是说清误会，各自承担选择，不强行反转。',3,2400),
           ('悬疑三章','我接手一家修表铺，发现三位顾客拿来同一块表的不同零件。谜底来自正常生活中的误会，不涉及危险操作。',3,2400),
           ('情感三章','我和分居的丈夫共同照料一只年老的猫，在最后一个夏天重新认识彼此，最终平静分开。',3,2400),
           ('完整短故事','我替退休的母亲经营社区早餐店，旧顾客赊账、新房东涨租，我发现母亲一直隐瞒失去味觉的事实。围绕经营选择和母女关系展开，结局保住彼此尊严，转为预约小厨房，不安排突然暴富或反派倒台。',6,8000)]
    results=json.loads((target/'results.json').read_text(encoding='utf-8')) if (target/'results.json').exists() else []
    def execute(job,book,name):
        started=time.time()
        if job['status']=='candidate_ready':
            return
        # Test-only recovery authorization: bounded once, all existing cost retained.
        if job['status'] in {'recoverable_error','running'}:
            generation=job.get('retry_generation',0)+(0 if 'TypeError' in (job.get('error') or '') else 1)
            store.update_job(job['id'],status='queued',retry_generation=generation)
        with SqliteSaver.from_conn_string(str(store.folder/'checkpoints.sqlite3')) as saver:
            engine=Engine(store,gateway,saver)
            for _ in range(180):
                tick(store,engine)
                current=store.get('jobs',job['id'])
                print(encode(dict(case=name,stage=current['stage'],status=current['status'],calls=current['budget']['calls'])),flush=True)
                if current['status']=='waiting_author':
                    # Test fixture approval, never approval of the user's live manuscript.
                    store.update_job(job['id'],stage='write',status='queued')
                elif current['status'] not in {'queued','running'}:
                    break
        view=store.projection(book['id'])
        current=store.get('jobs',job['id'])
        result=dict(case=name,book_id=book['id'],status=current['status'],error=current.get('error'),
                    elapsed=round(time.time()-started,1),budget=current['budget'],round=current['round'],
                    chapter_lengths=[len(c['text']) for c in (view['candidate'] or {}).get('chapters',[])],issues=view['book']['issues'])
        results[:]=[r for r in results if r['case']!=name]
        results.append(result)
        (target/'results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
        (target/(name+'.json')).write_text(json.dumps(view,ensure_ascii=False,indent=2),encoding='utf-8')
    for name,premise,count,chars in cases:
        with store.tx() as db:
            row=db.execute('SELECT data FROM jobs WHERE idem=?',(name,)).fetchone()
        if row:
            job=json.loads(row[0]);book=store.get('books',job['book_id'])
            if name=='完整短故事' and book['brief']['chapter_count']!=count and not job['revision']:
                # Resize the untouched test fixture; preserve every previous call.
                with store.tx() as db:
                    book['brief_history'].append(book['brief'])
                    book['brief']={**book['brief'],'chapter_count':count,'target_chars':chars}
                    if book['plan']:book['plan_history'].append(book['plan'])
                    book['plan']=None
                    book['version']+=1
                    job.update(stage='plan',status='queued')
                    store.put('books',book['id'],book,db);store.put('jobs',job['id'],job,db)
        else:
            book=store.create_book(name,dict(premise=premise,genre=name,pov='第一人称',ending='',constraints='不改写核心人物动机和结局',chapter_count=count,target_chars=chars))
            budget=dict(base_calls=40,hard_calls=80,base_tokens=1000000,hard_tokens=2000000,hard_cost=None)
            job=store.create_job(book['id'],0,'write','',budget,name,snap)
        execute(job,book,name)
    legacy=next((ROOT/'短篇').glob('*/.agent/state.json'))
    shutil.copytree(legacy.parent.parent,target/'短篇'/legacy.parent.parent.name,dirs_exist_ok=True)
    migrate(target,True)
    book=next(b for b in store.all('books') if b.get('legacy'))
    inherited=next(j for j in store.all('jobs') if j['book_id']==book['id'] and j.get('instruction','').startswith('继续旧稿'))
    store.update_job(inherited['id'],status='cancelled')
    job=store.create_job(book['id'],book['version'],'revise','优先处理第5章机械重复，第6至11章篇幅与第一人称叙述；保留核心事件，不增加解释性的证物。',
        dict(base_calls=40,hard_calls=80,base_tokens=1000000,hard_tokens=2000000,hard_cost=None),'legacy-regression',snap)
    if job['status'] in {'paused','cancelled'}:store.update_job(job['id'],status='queued',control=None,retry_generation=job.get('retry_generation',0)+1)
    execute(job,book,'旧稿回归')
    print('RESULTS '+str(target/'results.json'),flush=True)


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--resume');args=parser.parse_args()
    run(args.resume)
