import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from fastapi.testclient import TestClient

from agent_runtime.config import load_settings
from agent_runtime.v2.store import Store, Conflict
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.engine import Engine, join_fragment
from agent_runtime.v2.worker import tick
from agent_runtime.v2.api import create_app


@pytest.fixture
def setup(tmp_path):
    root=Path(__file__).parents[1]
    shutil.copytree(root/'skills',tmp_path/'skills')
    for name in ('本机规则.md','投稿指南_腾讯文档_清洗版.md'):
        shutil.copy(root/name,tmp_path/name)
    (tmp_path/'短篇').mkdir()
    store=Store(tmp_path)
    settings=load_settings(tmp_path)
    return store,settings


def response(text,finish='stop'):
    return dict(text=text,finish_reason=finish,usage={'total_tokens':100,'prompt_tokens':50,'completion_tokens':50})


def supported_result(count=1):
    return [dict(outcome='完成计划中的选择', subject='主角', prerequisites='执行各章计划的动作并保留其结果',
                 established_chapters=list(range(1, count+1)), status='supported')]


def fake(profile,messages,output,json_mode,task):
    payload=json.loads(messages[-1]['content'])
    if task=='plan':
        return response(json.dumps(dict(title='测试故事',lead='一个决定。',causal_checks=supported_result(payload['作者要求']['chapter_count']),chapters=[dict(goal=f'第{i}章事件',target_chars=100) for i in range(payload['作者要求']['chapter_count'])])))
    if task=='write':
        return response(('我推开门，终于说出了那个决定。'*8)+'\n<CHAPTER_END>')
    if task=='extract':
        return response('{"facts":[]}')
    if task in {'review','compliance','pov_review'}:
        return response('{"issues":[]}')
    if task=='repair':
        return response('{"patches":[],"protected_change":false}')
    if task=='scene_select':
        pick=min(payload['候选'],key=lambda c:abs(c['actual_chars']-payload['当前场景']['target_chars']))
        return response(json.dumps(dict(selected=pick['index'],quote=pick['text'],reason='符合当前场景目标')))
    raise AssertionError(task)


def new_job(store,settings,transport=fake,count=3):
    gateway=Gateway(store,settings,transport)
    book=store.create_book('测试',dict(premise='一次选择',pov='第一人称',chapter_count=count,target_chars=100*count))
    budget=dict(base_calls=3,hard_calls=80,base_tokens=100000,hard_tokens=2000000,hard_cost=None)
    job=store.create_job(book['id'],0,'write','',budget,'test-idempotency',snapshot(store.root,gateway.defaults()))
    return gateway,book,job


def test_fresh_gateway_defaults_use_hybrid_model_roles(setup):
    store, settings = setup
    profiles = Gateway(store, settings).defaults()
    assert profiles["writer"]["model"] == "Qwen/Qwen3.5-35B-A3B"
    assert profiles["writer"]["context_window"] == 262144
    assert profiles["writer"]["input_price"] == 0.4
    assert profiles["writer"]["output_price"] == 3.2
    assert profiles["editor"]["model"] == "Qwen/Qwen3.5-122B-A10B"
    assert profiles["editor"]["context_window"] == 262144
    assert profiles["editor"]["input_price"] == 0.8
    assert profiles["editor"]["output_price"] == 6.4


def test_unlimited_request_count_keeps_token_guard(setup):
    store, settings = setup
    gateway, book, job = new_job(store, settings)
    current = store.get("jobs", job["id"])
    current["budget"].update(hard_calls=None, base_calls=1, hard_tokens=1000000)
    store.update_job(job["id"], budget=current["budget"])
    for index in range(5):
        gateway.call(job["id"], f"unlimited-{index}", "extract", {"任务": "提取", "JSON_CONTRACT": {"facts": []}})
    budget = store.get("jobs", job["id"])["budget"]
    assert budget["calls"] == 5 and budget["hard_calls"] is None


def test_rewrite_from_settings_purges_content_and_is_idempotent(setup):
    store, settings = setup
    gateway = Gateway(store, settings, fake)
    book = store.create_book("设定保留", dict(premise="核心梗", pov="第一人称", chapter_count=1, target_chars=1000))
    with store.tx() as db:
        current = store.get("books", book["id"], db)
        current["plan"] = dict(title="设定保留", lead="导语", chapters=[dict(number=1, goal="完成选择", target_chars=1000)])
        current["version"] += 1
        store.put("books", book["id"], current, db)
    budget = dict(base_calls=2, hard_calls=None, base_tokens=100000, hard_tokens=2000000, hard_cost=None)
    old = store.create_job(book["id"], 1, "write", "旧任务", budget, "old-job-idem", snapshot(store.root, gateway.defaults()))
    store.control(old["id"], "cancel")
    expected = store.get("books", book["id"])["version"]
    clean_book, new_job, reused = store.reset_for_rewrite(
        book["id"], expected, "保留设定重写", budget, "rewrite-idem-1", snapshot(store.root, gateway.defaults())
    )
    assert not reused and clean_book["plan"] and clean_book["accepted"] is None and clean_book["candidate"] is None
    assert new_job["stage"] == "write" and new_job["rewrite_from_settings"]
    assert store.all("revisions") == []
    again_book, again_job, reused = store.reset_for_rewrite(
        book["id"], 999, "保留设定重写", budget, "rewrite-idem-1", snapshot(store.root, gateway.defaults())
    )
    assert reused and again_job["id"] == new_job["id"] and again_book["plan"] == clean_book["plan"]


def test_force_export_saves_unadopted_incomplete_candidate(setup):
    store, settings = setup
    gateway, book, job = new_job(store, settings)
    store.control(job["id"], "cancel")
    with store.tx() as db:
        current = store.get("books", book["id"], db)
        revision = store.revision(
            db, current,
            [dict(number=1, text="这是一个未完成候选片段。", complete=False)],
            [], "test-force-export", complete=False,
        )
    client = TestClient(create_app(store.root))
    view = store.projection(book["id"])
    result = client.post(
        f"/api/v2/books/{book['id']}/exports/force",
        json=dict(expected_version=view["book"]["version"]),
    )
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["forced"] and not data["formal"] and "未采纳" in data["path"]
    assert "未采纳候选稿" in data["warning"]
    assert Path(data["path"]).read_text(encoding="utf-8").endswith("这是一个未完成候选片段。")
    assert store.get("books", book["id"])["accepted"] is None


def test_full_graph_and_adoption(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings)
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver)
        tick(store,engine)
        assert store.get('jobs',job['id'])['status']=='waiting_author'
        client=TestClient(create_app(store.root))
        version=store.get('books',book['id'])['version']
        r=client.post(f"/api/v2/jobs/{job['id']}/decisions",json=dict(action='approve_outline',expected_version=version))
        assert r.status_code==200,r.text
        for _ in range(30):
            if not tick(store,engine):break
    done=store.get('jobs',job['id'])
    assert done['status']=='candidate_ready',done.get('error')
    assert done['round']<=2
    view=store.projection(book['id'])
    assert len(view['candidate']['chapters'])==3
    assert view['accepted'] is None
    with pytest.raises(Conflict, match='验收'):
        store.adopt(book['id'],view['candidate']['id'],view['book']['version'])
    store.adopt(book['id'],view['candidate']['id'],view['book']['version'], author_override=True, override_reason='测试作者明确选择采纳当前完整候选')
    assert store.get('books',book['id'])['accepted']==view['candidate']['id']


def test_response_replay_no_extra_charge(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings)
    payload={'任务':'提取','JSON_CONTRACT':{'facts':[]}}
    first=gateway.call(job['id'],'one','extract',payload)
    second=Gateway(Store(store.root),settings,lambda *args:pytest.fail('duplicate call')).call(job['id'],'one','extract',payload)
    assert first==second
    assert store.get('jobs',job['id'])['budget']['calls']==1


def test_hard_budget_and_unknown_results(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings,lambda *a:(_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(Conflict):gateway.call(job['id'],'one','write',{'task':'x'})
    with pytest.raises(Conflict,match='未知'):gateway.call(job['id'],'one','write',{'task':'x'})
    assert store.get('jobs',job['id'])['budget']['calls']==1
    current=store.get('jobs',job['id']);current['budget']['hard_calls']=1
    store.update_job(job['id'],budget=current['budget'])
    with pytest.raises(Conflict,match='上限'):gateway.call(job['id'],'two','write',{'task':'x'})


def test_duplicate_job_and_version_conflict(setup):
    store,settings=setup
    gateway,book,job=new_job(store,settings)
    duplicate=store.create_job(book['id'],999,'write','',job['request']['budget'],'test-idempotency',{})
    assert duplicate['id']==job['id']
    with pytest.raises(Conflict):store.create_job(book['id'],0,'write','',{},'other-key',{})
    with pytest.raises(Conflict):store.edit(book['id'],99,1,'changed')


def test_invalid_review_never_repairs_and_bounded_loops(setup):
    store,settings=setup
    def transport(*args):
        if args[-1]=='review':
            return response(json.dumps({'issues':[dict(chapter=1,paragraph=1,quote='不存在的引文',category='因果',certainty='clear')]}))
        return fake(*args)
    gateway,book,job=new_job(store,settings,transport,count=1)
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver);tick(store,engine)
        store.update_job(job['id'],stage='write',status='queued')
        for _ in range(25):
            if not tick(store,engine):break
    done=store.get('jobs',job['id'])
    assert done['status']=='candidate_ready'
    assert done['issues'][0]['status']=='invalid'
    assert done['round']<=2


def test_truncated_keeps_fragments(setup):
    store,settings=setup
    def truncated(*args):
        return response('未完的正文','length') if args[-1]=='write' else fake(*args)
    gateway,book,job=new_job(store,settings,truncated,count=1)
    with SqliteSaver.from_conn_string(str(store.folder/'cp.sqlite')) as saver:
        engine=Engine(store,gateway,saver);tick(store,engine)
        store.update_job(job['id'],stage='write',status='queued');tick(store,engine)
    current=store.get('jobs',job['id'])
    assert current['status']=='recoverable_error'
    assert current['partial']['text']
    assert current['budget']['calls']==4
    assert store.get('books',book['id'])['accepted'] is None


def test_overlap():
    assert join_fragment('我推开门。','门。桌上有信。')=='我推开门。桌上有信。'
