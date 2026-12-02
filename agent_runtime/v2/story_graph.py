"""Evidence-bound story relations, state history and conservative current views."""
from __future__ import annotations
import json
from collections import defaultdict
from .primitives import digest, encode
from .story import cast, valid_fact, narrator_name

PREDICATES = frozenset({"parent_of","sibling_of","spouse_of","knows","holds","related_to"})
PROJECTION_VERSION = 3
KINDS = frozenset({"person","item","information","place"})
ATTRIBUTES = frozenset({"holder","location","status","knowledge","relationship"})


def normalize_relations(value):
    result=[]
    for row in value if isinstance(value,list) else []:
        if not isinstance(row,dict) or row.get("predicate") not in PREDICATES:
            continue
        if not all(isinstance(row.get(k),str) and row[k].strip() for k in ("subject","object")):
            continue
        if row.get("operation","set") not in {"set","remove"}:
            continue
        default_object={"holds":"item","knows":"information"}.get(row["predicate"],"person")
        result.append(dict(subject=row["subject"].strip(),object=row["object"].strip(),predicate=row["predicate"],
            subject_kind=row.get("subject_kind") if row.get("subject_kind") in KINDS else "person",
            object_kind=row.get("object_kind") if row.get("object_kind") in KINDS else default_object,
            operation=row.get("operation","set")))
    return result[:8]


def normalize_changes(value):
    result=[]
    for row in value if isinstance(value,list) else []:
        if not isinstance(row,dict) or row.get("attribute") not in ATTRIBUTES:
            continue
        if not all(isinstance(row.get(k),str) and row[k].strip() for k in ("entity","value")):
            continue
        if row.get("operation") not in {"set","clear"} or row.get("temporal_scope") not in {"current","past","future","unknown"}:
            continue
        result.append(dict(entity=row["entity"].strip(),attribute=row["attribute"],value=row["value"].strip(),
            entity_kind=row.get("entity_kind") if row.get("entity_kind") in KINDS else "item",
            value_kind=row.get("value_kind") if row.get("value_kind") in KINDS else "information",
            operation=row["operation"],temporal_scope=row["temporal_scope"]))
    return result[:8]


def project(revision, plan, brief=None):
    brief=brief or {}
    entities={}
    aliases=defaultdict(set)
    ambiguous=[]
    narrator=narrator_name(brief,plan)
    def entity(name,kind="person",quote="",author=False):
        if not isinstance(name,str) or not name.strip():
            return None
        name=name.strip()
        if name=="我" and narrator:
            name=narrator
        candidates=aliases.get(name,set()) if kind=="person" else set()
        if len(candidates)>1:
            if name not in ambiguous: ambiguous.append(name)
            return None
        if candidates:
            return next(iter(candidates))
        if not author and name not in quote:
            return None
        key=kind+"_"+digest(name)[:16]
        entities.setdefault(key,dict(id=key,name=name,kind=kind,origin="author" if author else "extraction"))
        return key
    for person in cast(plan):
        if not person.get("name"): continue
        key=entity(person["name"],author=True)
        aliases[person["name"]].add(key)
        for alias in person.get("aliases",[]) if isinstance(person.get("aliases"),list) else []:
            if isinstance(alias,str) and alias.strip():aliases[alias.strip()].add(key)
    if narrator and narrator not in {"我","主角","原稿中的我"}:
        key=entity(narrator,author=True)
        aliases[narrator].add(key)
        aliases["我"].add(key)
    history=[]; relations=[]; events=[]
    for fact in revision.get("facts",[]):
        if not valid_fact(fact,revision["chapters"]):
            continue
        quote=fact.get("quote","")
        chapter=next((c for c in revision["chapters"] if c["number"]==fact["chapter"]),None)
        if not isinstance(quote,str) or not quote or not chapter or quote not in chapter["text"]:
            continue
        source_name=fact.get("source_narrator")
        if isinstance(source_name,str) and source_name and "我" in quote:
            # The narrator was captured by the extractor, not reinterpreted
            # through a later outline's different narrator.
            key=entity(source_name,author=True)
            aliases[source_name].add(key)
        source=dict(fact_id=fact.get("id") or "fact_"+digest([fact["chapter"],quote,fact.get("content")])[:20],
            chapter=fact["chapter"],paragraph=fact.get("paragraph",0),quote=quote,
            source_hash=fact["source_hash"],source_revision=fact.get("source_revision"),
            status=fact.get("status","pending"),event_mode=fact.get("event_mode","uncertain"),
            time=fact.get("time",""),temporal_scope=fact.get("temporal_scope","unknown"),
            learned_via=fact.get("learned_via",""),
            position=chapter["text"].find(quote),content=fact.get("content",""))
        events.append({**source,"kind":fact.get("kind","source_excerpt")})
        # Claims, memories and future plans remain historical evidence. They
        # cannot silently establish a character's current world state.
        eligible=(source["event_mode"]=="occurrence" and fact.get("status")!="character_speech"
                  and fact.get("kind")!="character_speech" and source["temporal_scope"]=="current")
        for relation in normalize_relations(fact.get("relations")):
            left=entity(relation["subject"],relation["subject_kind"],quote)
            right=entity(relation["object"],relation["object_kind"],quote)
            if left and right:
                relations.append({**source,**relation, "source":left,"target":right,
                    "current_eligible":eligible and source["temporal_scope"]=="current"})
                if relation["predicate"]=="holds" and relation["object_kind"]=="item":
                    history.append({**source,"entity":relation["object"],"entity_id":right,"entity_kind":"item",
                        "attribute":"holder","value":relation["subject"],"value_id":left,"value_kind":"person",
                        "operation":"clear" if relation["operation"]=="remove" else "set","current_eligible":eligible})
                if relation["predicate"]=="knows" and relation["subject_kind"]=="person":
                    history.append({**source,"entity":relation["subject"],"entity_id":left,"entity_kind":"person",
                        "attribute":"knowledge","value":relation["object"],"value_id":right,"value_kind":"information",
                        "operation":"clear" if relation["operation"]=="remove" else "set","current_eligible":eligible})
        for row in normalize_changes(fact.get("state_changes")):
            left=entity(row["entity"],row["entity_kind"],quote)
            if not left:continue
            target_kind={"holder":"person","location":"place","knowledge":"information"}.get(row["attribute"],row["value_kind"])
            target=entity(row["value"],target_kind,quote)
            if row["attribute"] in {"holder","knowledge","location"} and not target:
                continue
            history.append({**source,**row,"entity_id":left,"value_id":target,
                "current_eligible":eligible and row["temporal_scope"]=="current"})
    return dict(version=PROJECTION_VERSION,revision=revision.get("id"),entities=list(entities.values()),
                relation_history=relations,state_history=history,events=events,ambiguous_entities=ambiguous)


def _latest(rows,key):
    groups=defaultdict(list)
    for row in rows: groups[key(row)].append(row)
    output=[]
    for records in groups.values():
        order=max((r["chapter"],r.get("position",0)) for r in records)
        latest=[r for r in records if (r["chapter"],r.get("position",0))==order]
        values={(r.get("value") or r.get("object"),r["operation"]) for r in latest}
        if len(values)>1:
            output.append({**latest[0],"conflict":True,"alternatives":latest,"status":"uncertain"})
        else:
            # Equal extraction entries share evidence; explicit author
            # confirmation takes precedence only for that same position/value.
            output.append({**next((r for r in latest if r["status"]=="author_confirmed"),latest[0]),"conflict":False})
    return output


def view(graph,before_chapter=None):
    def allowed(row):
        return before_chapter is None or row["chapter"]<before_chapter
    states=_latest([r for r in graph["state_history"] if r["current_eligible"] and allowed(r)],
        lambda r:(r["entity_id"],r["attribute"],r["value"] if r["attribute"]=="knowledge" else ""))
    links=_latest([r for r in graph["relation_history"] if r["current_eligible"] and allowed(r)],
        lambda r:(r["source"],r["predicate"],r["target"]))
    links=[r for r in links if r["operation"]!="remove" or r["conflict"]]
    holder_keys={r["entity_id"] for r in states if r["attribute"]=="holder"}
    knowledge_keys={(r["entity_id"],r.get("value_id")) for r in states if r["attribute"]=="knowledge"}
    links=[r for r in links if not (r["predicate"]=="holds" and r["target"] in holder_keys) and
           not (r["predicate"]=="knows" and (r["source"],r["target"]) in knowledge_keys)]
    for state in states:
        predicate={"holder":"holds","knowledge":"knows"}.get(state["attribute"])
        if predicate and state.get("value_id") and not state["conflict"] and state["operation"]!="clear":
            left,right=(state["value_id"],state["entity_id"]) if predicate=="holds" else (state["entity_id"],state["value_id"])
            links.append({**state,"source":left,"target":right,"predicate":predicate,"derived_from":"state"})
    visible={r["entity_id"] for r in states}|{n for r in links for n in (r["source"],r["target"])}
    for row in graph["state_history"]:
        if allowed(row):
            visible.add(row["entity_id"])
            if row.get("value_id"):visible.add(row["value_id"])
    for row in graph["relation_history"]:
        if allowed(row):visible.update((row["source"],row["target"]))
    nodes=[n for n in graph["entities"] if n["origin"]=="author" or n["id"] in visible]
    return dict(revision=graph["revision"],before_chapter=before_chapter,entities=nodes,relations=links,
                current_states=states,history=[r for r in graph["state_history"] if allowed(r)],
                ambiguous_entities=graph["ambiguous_entities"],
                note="模型抽取仍待确认；原文、知情时间与故事时间分别保留，回忆和说法不作为当前事实。")


def projection_key(revision, plan, brief):
    return digest([PROJECTION_VERSION, revision["id"], revision["hash"], digest(revision["facts"]),
                   plan, brief.get("narrator_name")])


class StoryGraphRepository:
    def __init__(self,store):
        self.store=store

    def ensure(self,revision,plan,brief):
        key = projection_key(revision, plan, brief)
        with self.store.read() as db:
            row=db.execute("SELECT data FROM story_graphs WHERE id=?",(key,)).fetchone()
            if row:return key,json.loads(row[0])
        graph=project(revision,plan,brief)
        with self.store.tx() as db:
            db.execute("INSERT OR IGNORE INTO story_graphs VALUES(?,?,?,?)",(key,revision["book_id"],revision["id"],encode(graph)))
            for node in graph["entities"]:
                db.execute("INSERT OR IGNORE INTO story_entities VALUES(?,?,?,?)",(key,node["id"],node["name"],encode(node)))
            for index,relation in enumerate(graph["relation_history"]):
                db.execute("INSERT OR IGNORE INTO story_relations VALUES(?,?,?,?,?,?)",
                    (key,index,relation["source"],relation["predicate"],relation["target"],encode(relation)))
        return key,graph

    def query(self,revision,plan,brief,entity_name=None,hops=1,before_chapter=None):
        if not 0<=hops<=3:raise ValueError("关系查询深度只能为0至3")
        _,graph=self.ensure(revision,plan,brief)
        result=view(graph,before_chapter)
        if not entity_name:return result
        frontier={e["id"] for e in result["entities"] if e["name"]==entity_name or e["id"]==entity_name}
        found=set(frontier)
        for _ in range(hops):
            adjacent={n for r in result["relations"] if r["source"] in frontier or r["target"] in frontier
                      for n in (r["source"],r["target"])}
            frontier=adjacent-found
            found.update(frontier)
            if not frontier:break
        return {**result,"entities":[e for e in result["entities"] if e["id"] in found],
                "relations":[r for r in result["relations"] if r["source"] in found and r["target"] in found],
                "current_states":[r for r in result["current_states"] if r["entity_id"] in found or r.get("value_id") in found],
                "history":[r for r in result["history"] if r["entity_id"] in found or r.get("value_id") in found]}
