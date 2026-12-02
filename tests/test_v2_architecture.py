import json
import pytest
from fastapi.testclient import TestClient
from types import SimpleNamespace

from test_v2_runtime import setup, new_job, fake, response
from agent_runtime.v2.store import Store, digest, encode, Conflict
from agent_runtime.v2.story import fact_fields
from agent_runtime.v2.story_graph import project, view, StoryGraphRepository
from agent_runtime.v2.context import ContextBuilder
from agent_runtime.v2.worker import tick
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.api import create_app
from agent_runtime.v2.budget import BudgetLedger
from agent_runtime.v2.response_contracts import ResponseContracts


def fixture():
    texts=["甲拿到了钥匙。","甲想起以前乙拿走钥匙的事。","甲把钥匙交给乙。"]
    chapters=[dict(number=i+1,text=text,complete=True) for i,text in enumerate(texts)]
    plan=dict(narrator_name="甲",characters=[dict(name="甲"),dict(name="乙"),dict(name="丙")],
              chapters=[dict(number=i+1,goal="推进甲和乙的事件",target_chars=100) for i in range(3)])
    facts=[]
    for i,(holder,mode,scope) in enumerate([("甲","occurrence","current"),("乙","recall","past"),("乙","occurrence","current")]):
        facts.append(dict(id=f"f{i+1}",kind="item",chapter=i+1,paragraph=1,quote=texts[i],content=texts[i],
            source_hash=digest(texts[i]),status="pending",event_mode=mode,temporal_scope=scope,
            state_changes=[dict(entity="钥匙",entity_kind="item",attribute="holder",value=holder,value_kind="person",
                                operation="set",temporal_scope=scope)]))
    rev=dict(id="rev",book_id="book",hash=digest(chapters),chapters=chapters,facts=facts)
    return rev,plan


def test_current_holder_uses_occurrence_and_keeps_history():
    rev,plan=fixture()
    graph=project(rev,plan)
    final=view(graph)
    assert final["current_states"][0]["value"]=="乙"
    assert final["current_states"][0]["status"]=="pending"
    assert len(final["history"])==3
    before=view(graph,3)
    assert before["current_states"][0]["value"]=="甲"
    assert len(before["history"])==2
    assert final["current_states"][0]["time"]==""


@pytest.mark.parametrize("mode,kind,status,scope",[
    ("claim","item","pending","current"),
    ("occurrence","character_speech","pending","current"),
    ("occurrence","item","character_speech","current"),
    ("occurrence","item","pending","future"),
    ("uncertain","item","pending","current"),
])
def test_claims_plans_and_uncertain_events_do_not_set_current_state(mode,kind,status,scope):
    rev,plan=fixture()
    rev["facts"][2].update(event_mode=mode,kind=kind,status=status,temporal_scope=scope)
    assert view(project(rev,plan))["current_states"][0]["value"]=="甲"


def test_dependency_invalidation_and_rejection_remove_current_state():
    rev,plan=fixture()
    rev["facts"][2]["dependencies"]=[dict(chapter=1,hash=digest("旧版"))]
    assert view(project(rev,plan))["current_states"][0]["value"]=="甲"
    rev["facts"][2].pop("dependencies")
    rev["facts"][2]["status"]="rejected"
    assert view(project(rev,plan))["current_states"][0]["value"]=="甲"


def test_conflicting_changes_with_same_evidence_are_not_arbitrarily_chosen():
    rev,plan=fixture()
    rev["facts"][2]["state_changes"].append({**rev["facts"][2]["state_changes"][0],"value":"甲"})
    result=view(project(rev,plan))["current_states"][0]
    assert result["conflict"] and result["status"]=="uncertain"
    assert len(result["alternatives"])==2


def test_ambiguous_alias_is_not_merged_and_unquoted_holder_is_rejected():
    rev,plan=fixture()
    plan["characters"]=[dict(name="甲",aliases=["老师"]),dict(name="乙",aliases=["老师"])]
    rev["facts"][2]["state_changes"][0]["value"]="老师"
    graph=project(rev,plan)
    assert graph["ambiguous_entities"]==["老师"]
    assert view(graph)["current_states"][0]["value"]=="甲"
    rev["facts"][2]["state_changes"][0]["value"]="不存在的人"
    assert view(project(rev,plan))["current_states"][0]["value"]=="甲"


def test_clear_knowledge_also_removes_explicit_knows_relation():
    text="甲知道密码。后来甲忘记了密码。"
    rev=dict(id="r",chapters=[dict(number=1,text=text)],facts=[])
    for quote,op in [("甲知道密码。","set"),("甲忘记了密码。","clear")]:
        rev["facts"].append(dict(kind="knowledge",chapter=1,quote=quote,status="pending",source_hash=digest(text),
            event_mode="occurrence",temporal_scope="current",relations=(
                [dict(subject="甲",predicate="knows",object="密码",object_kind="information")] if op=="set" else []),
            state_changes=[dict(entity="甲",entity_kind="person",attribute="knowledge",value="密码",
                                operation=op,temporal_scope="current")]))
    result=view(project(rev,{}))
    assert result["current_states"][0]["operation"]=="clear" and result["relations"]==[]
    assert len(result["history"])==3


def test_withdrawn_item_is_still_queryable_with_its_history(setup):
    store,_=setup
    rev,plan=fixture()
    rev["facts"][2]["state_changes"][0].update(operation="clear",value="甲")
    result=StoryGraphRepository(store).query(rev,plan,{},"钥匙",0)
    assert len(result["history"])==3
    assert result["current_states"][0]["operation"]=="clear"
    assert not any(r["predicate"]=="holds" for r in result["relations"])


def test_knowledge_preserves_learning_source_separately_from_story_time():
    text="乙把秘密告诉甲。"
    fact=dict(kind="knowledge",chapter=1,quote=text,status="pending",source_hash=digest(text),
        learned_via="乙当面告诉甲",time="第二天",event_mode="occurrence",temporal_scope="current",
        state_changes=[dict(entity="甲",entity_kind="person",attribute="knowledge",value="秘密",
                            operation="set",temporal_scope="current")])
    result=view(project(dict(id="r",chapters=[dict(number=1,text=text)],facts=[fact]),{}))
    state=result["current_states"][0]
    assert state["learned_via"]=="乙当面告诉甲"
    assert state["time"]=="第二天" and state["chapter"]==1 and state["status"]=="pending"


def test_holds_relations_produce_one_latest_holder():
    rev,plan=fixture()
    for fact,person in zip(rev["facts"],["甲","乙","乙"]):
        fact.pop("state_changes")
        fact["relations"]=[dict(subject=person,predicate="holds",object="钥匙",object_kind="item")]
    result=view(project(rev,plan))
    assert result["current_states"][0]["value"]=="乙"
    assert len([r for r in result["relations"] if r["predicate"]=="holds"])==1


def test_fact_schema_cannot_import_trust_or_invalid_graph_properties():
    rev,plan=fixture()
    raw=dict(rev["facts"][2],status="author_confirmed",relations=[
        dict(subject="甲",predicate="made_up",object="乙")],state_changes=[
        dict(entity="钥匙",attribute="holder",value="乙",operation="invalid",temporal_scope="current")])
    clean=fact_fields(raw,3,rev,plan)
    assert "status" not in clean and "relations" not in clean and "state_changes" not in clean
    assert clean["temporal_scope"]=="current"


def test_first_person_state_is_bound_to_source_narrator():
    rev,plan=fixture()
    rev["chapters"][0]["text"]="我拿到了钥匙。"
    raw=dict(rev["facts"][0],quote="我拿到了钥匙。")
    raw["state_changes"][0]["value"]="我"
    fact=fact_fields(raw,1,rev,plan,dict(narrator_name="主角"))
    assert fact["source_narrator"]=="甲"
    assert fact["state_changes"][0]["value"]=="甲"
    fact.update(chapter=1,quote=raw["quote"],status="pending",source_hash=digest(raw["quote"]))
    rev["facts"]=[fact]
    later={**plan,"narrator_name":"乙"}
    assert view(project(rev,later,dict(narrator_name="乙")))["current_states"][0]["value"]=="甲"


def test_sqlite_graph_query_has_revision_isolation_and_bounded_hops(setup):
    store,_=setup
    rev,plan=fixture()
    text="甲是乙的父亲。乙与丙结婚。"
    rev["chapters"]=[dict(number=1,text=text)]
    rev["facts"]=[dict(chapter=1,quote=text,source_hash=digest(text),kind="relationship",
        event_mode="occurrence",temporal_scope="current",status="author_confirmed",
        relations=[dict(subject="甲",predicate="parent_of",object="乙"),
                   dict(subject="乙",predicate="spouse_of",object="丙")])]
    rev["hash"]=digest(rev["chapters"])
    repo=StoryGraphRepository(store)
    one=repo.query(rev,plan,{},"甲",1)
    assert {e["name"] for e in one["entities"]}=={"甲","乙"}
    two=repo.query(rev,plan,{},"甲",2)
    assert {e["name"] for e in two["entities"]}=={"甲","乙","丙"}
    assert all(r["status"]=="author_confirmed" for r in two["relations"])
    assert repo.query(rev,plan,{},"陌生人",2)["entities"]==[]
    assert repo.query(rev,plan,{},"甲",2,1)["relations"]==[]
    with pytest.raises(ValueError):repo.query(rev,plan,{},"甲",4)
    with store.read() as db:
        assert db.execute("SELECT count(*) FROM story_relations").fetchone()[0]==2
    changed={**rev,"id":"other","facts":[]}
    assert repo.query(changed,plan,{},"甲",2)["relations"]==[]


def test_new_revisions_share_content_and_split_memory(setup):
    store,_=setup
    book=store.create_book("测试",dict(premise="测试",chapter_count=1,target_chars=100))
    chapter=dict(number=1,text="甲拿到钥匙。",complete=True)
    with store.tx() as db:
        first=store.revision(db,book,[chapter],[],complete=True)
        second=store.revision(db,book,[chapter],[dict(content="新记忆")],complete=True)
        raw=json.loads(db.execute("SELECT data FROM revisions WHERE id=?",(second["id"],)).fetchone()[0])
        assert "chapters" not in raw and "facts" not in raw
        assert db.execute("SELECT count(*) FROM chapter_versions").fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM content_versions").fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM memory_versions").fetchone()[0]==2
    assert first["content_version"]==second["content_version"]
    assert first["memory_version"]!=second["memory_version"]
    assert store.get("revisions",first["id"])["facts"]==[]
    assert store.get("revisions",second["id"])["chapters"]==[chapter]


def test_budget_extension_does_not_lower_existing_token_base_and_unknown_usage_is_reserved():
    ledger=BudgetLedger()
    budget=dict(calls=1,tokens=0,cost=0,base_calls=1,hard_calls=20,base_tokens=100000,hard_tokens=200000)
    reserved=ledger.reserve(budget,100,500,200,dict(input_price=1,output_price=2))
    assert budget["base_tokens"]==100000
    assert reserved.tokens==800 and budget["tokens"]==800
    ledger.settle(budget,reserved,{})
    assert budget["tokens"]==800 and budget["cost"]==reserved.cost
    with pytest.raises(Conflict):
        ledger.reserve({**budget,"hard_tokens":800},100,500,0,dict(input_price=1,output_price=2))


def test_response_contracts_are_provider_independent_and_reject_truncation():
    contracts=ResponseContracts()
    value,repaired=contracts.parse(dict(text='{"facts":[]}',finish_reason="stop"),"extract",{})
    assert value=={"facts":[]} and not repaired
    with pytest.raises(ValueError):
        contracts.parse(dict(text='{"facts":[]}',finish_reason="length"),"extract",{})


def test_legacy_revision_is_read_without_rewriting_it(setup):
    store,_=setup
    rev,plan=fixture()
    raw=encode(rev)
    with store.tx() as db:
        db.execute("INSERT INTO revisions VALUES(?,?,?)",(rev["id"],rev["book_id"],raw))
    assert store.get("revisions",rev["id"])==rev
    assert store.all("revisions")==[rev]
    with store.read() as db:
        assert db.execute("SELECT data FROM revisions").fetchone()[0]==raw


def test_invalid_node_transition_rolls_back_content_and_versions(setup):
    store,settings=setup
    _,book,job=new_job(store,settings,count=1)
    def invalid(db,current,target):
        store.revision(db,target,[dict(number=1,text="不应提交。")])
        current["stage"]="finish"
        return {}
    with pytest.raises(Conflict,match="阶段变化"):
        store.node_commit(job["id"],"bad-transition",invalid)
    assert store.get("books",book["id"])["candidate"] is None
    assert store.all("revisions")==[]
    with store.read() as db:
        assert db.execute("SELECT count(*) FROM chapter_versions").fetchone()[0]==0


def test_tasks_rotate_between_books_at_node_boundaries(setup):
    store,settings=setup
    _,_,first=new_job(store,settings,count=1)
    book=store.create_book("第二部",dict(premise="另一故事",chapter_count=1,target_chars=100))
    second=store.create_job(book["id"],0,"write","",first["request"]["budget"],"second-book-idem",first["snapshot"])
    seen=[]
    graph=SimpleNamespace(get_state=lambda config:SimpleNamespace(next=()),
                          invoke=lambda state,config:seen.append(state["job_id"]))
    engine=SimpleNamespace(graph=graph)
    tick(store,engine);tick(store,engine)
    assert seen==[first["id"],second["id"]]
    restarted=Store(store.root)
    assert restarted.scheduled_jobs()[0]["id"]==first["id"]


def test_context_budget_keeps_relevant_character_and_current_state():
    rev,plan=fixture()
    for n in range(30):
        rev["facts"].append(dict(id=f"extra{n}",kind="event",chapter=1,paragraph=n+2,
            quote=rev["chapters"][0]["text"],content="丙的无关经历。"*80,source_hash=digest(rev["chapters"][0]["text"]),status="pending"))
    job=dict(stage="write",instruction="甲和乙商量钥匙",snapshot=dict(profiles=dict(writer=dict(context_window=8192))))
    book=dict(brief=dict(premise="故事",narrator_name="甲",constraints="保留身份"),plan=plan)
    result=ContextBuilder().build(job,book,rev,4)
    assert result["记忆选取"]["used_bytes"]<=result["记忆选取"]["budget_bytes"]
    assert result["记忆选取"]["included"]<len(rev["facts"])
    assert result["作者要求"]["constraints"]=="保留身份"
    assert any(f["id"]=="f3" for f in result["分类故事状态"]["item"])
    assert any(s["value"]=="乙" for s in result["当前人物与物品状态"])
    early=ContextBuilder().build(job,book,rev,1)
    assert early["当前人物与物品状态"]==[] and early["故事事实"]==[]


def test_context_focus_follows_actual_scene_cursor_instead_of_whole_chapter():
    rev,plan=fixture()
    plan["chapters"].append(dict(number=4,goal="甲乙丙分别行动",target_chars=1000,
        scenes=["甲和乙交接钥匙","丙出门调查"]))
    book=dict(brief=dict(premise="故事",narrator_name="甲",scene_chars=1600),plan=plan)
    job=dict(stage="write",instruction="",snapshot=dict(profiles=dict(writer=dict(max_output=8192))))
    first=ContextBuilder().build(job,book,rev,4)
    assert first["记忆选取"]["focused_characters"]==["乙","甲"]
    job["writing_state"]=dict(next_unit=1)
    second=ContextBuilder().build(job,book,rev,4)
    assert set(second["记忆选取"]["focused_characters"])=={"甲","丙"}


def test_graph_endpoint_validates_depth_and_new_extraction_contract(setup):
    store,settings=setup
    _,book,job=new_job(store,settings,count=3)
    rev,plan=fixture()
    with store.tx() as db:
        book=store.get("books",book["id"],db);book["plan"]=plan
        saved=store.revision(db,book,rev["chapters"],rev["facts"])
    client=TestClient(create_app(store.root))
    assert client.get(f"/api/v2/books/{book['id']}/story-graph?hops=4").status_code==422
    result=client.get(f"/api/v2/books/{book['id']}/story-graph?entity=乙&hops=1")
    assert result.status_code==200
    assert result.json()["current_states"][0]["value"]=="乙"
    assert client.get(f"/api/v2/books/{book['id']}/story-graph?before_chapter=99").status_code==422
    tasks=[]
    def transport(profile,messages,output,json_mode,task):
        payload=json.loads(messages[-1]["content"]);tasks.append(task)
        assert payload["JSON_CONTRACT"]["facts"][0]["state_changes"]
        assert payload["JSON_CONTRACT"]["facts"][0]["relations"]
        return response(json.dumps(dict(facts=[rev["facts"][2]])))
    from agent_runtime.v2.gateway import Gateway
    store.update_job(job["id"],stage="extract",revision=saved["id"],extract_chapter=3)
    Engine(store,Gateway(store,settings,transport),None).extract(dict(job_id=job["id"]))
    assert tasks==["extract"]
    new=store.get("revisions",store.get("jobs",job["id"])["revision"])
    assert any(f.get("state_changes") for f in new["facts"] if f["chapter"]==3)


def test_explicit_refresh_updates_only_memory_and_does_not_run_review_or_write(setup):
    store,settings=setup
    _,book,old_job=new_job(store,settings,count=3)
    store.control(old_job["id"],"cancel")
    revision,plan=fixture()
    with store.tx() as db:
        book=store.get("books",book["id"],db);book["plan"]=plan
        source=store.revision(db,book,revision["chapters"],[],complete=True)
        book["memory_dirty"]=True
        store.put("books",book["id"],book,db)
    store.adopt(book["id"],source["id"],book["version"], author_override=True, override_reason='测试作者明确采纳完整候选')
    client=TestClient(create_app(store.root))
    current=store.get("books",book["id"])
    result=client.post(f"/api/v2/books/{book['id']}/jobs",json=dict(kind="refresh_memory",
        expected_version=current["version"],idempotency_key="refresh-memory-test"))
    assert result.status_code==202
    job=result.json()
    assert job["budget"]["calls"]==0 and job["stage"]=="extract"
    tasks=[]
    def transport(profile,messages,output,json_mode,task):
        tasks.append(task)
        assert task=="extract"
        number=json.loads(messages[-1]["content"])["章节"]["number"]
        return response(json.dumps(dict(facts=[revision["facts"][number-1]])))
    from agent_runtime.v2.gateway import Gateway
    engine=Engine(store,Gateway(store,settings,transport),None)
    for _ in range(6):
        current=store.get("jobs",job["id"])
        if current["status"]=="completed":break
        getattr(engine,current["stage"])(dict(job_id=job["id"]))
    current=store.get("jobs",job["id"])
    assert current["status"]=="completed" and tasks==["extract"]*3
    latest=store.get("revisions",current["revision"])
    assert latest["content_version"]==source["content_version"]
    assert latest["chapters"]==source["chapters"]
    assert store.get("books",book["id"])["accepted"]==source["id"]
    assert store.projection(book["id"])["story_graph"]["current_states"][0]["value"]=="乙"


def test_legacy_confirmed_quote_can_get_new_pending_graph_without_changing_approval(setup):
    store,settings=setup
    _,book,job=new_job(store,settings,count=3)
    rev,plan=fixture()
    legacy={k:v for k,v in rev["facts"][2].items() if k not in {"state_changes","temporal_scope"}}
    legacy["status"]="author_confirmed"
    with store.tx() as db:
        book=store.get("books",book["id"],db);book["plan"]=plan
        saved=store.revision(db,book,rev["chapters"],[legacy],complete=True)
    from agent_runtime.v2.gateway import Gateway
    gateway=Gateway(store,settings,lambda *a:response(json.dumps(dict(facts=[rev["facts"][2]]))))
    store.update_job(job["id"],stage="extract",revision=saved["id"],extract_chapter=3)
    Engine(store,gateway,None).extract(dict(job_id=job["id"]))
    latest=store.get("revisions",store.get("jobs",job["id"])["revision"])
    assert legacy in latest["facts"]
    proposal=next(f for f in latest["facts"] if f.get("state_changes"))
    assert proposal["status"]=="pending" and proposal["id"]!=legacy["id"]
