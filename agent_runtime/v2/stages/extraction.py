from __future__ import annotations
from ..primitives import digest
from ..lifecycle import change
from ..gateway import FormatError
from ..story import memory, fact_fields, valid_fact, scenes
from ..runtime_helpers import paragraphs
from ..edit_impact import plan_valid


class ExtractionStage:
    def extract(self, state):
        job, book, revision = self.load(state)
        number = job["extract_chapter"]
        chapter = revision["chapters"][number-1]
        op = f"{job['id']}:extract:{revision['id']}:{number}"
        payload = dict(任务="提取当前正文明确发生的事件、人物知情范围、关系、物品与伏笔。最多12条，每条只保留对后续有用的事实和一句原文。角色说法单列，不凭空补全；knowledge必须说明谁通过什么途径知道了什么。事件填写参与人、动作、对象、时间和前后变化；区分当前发生occurrence、回忆recall、人物声称claim与uncertain。重复出现的事件沿用前文的参与人、动作和对象表述，但新时间、新后果必须保留，不为了制造一致而改写事实。depends_on仅列判断此条所依赖的前文章节，无法确定不要猜。只关联实际完成的scene_id，不把计划当已发生事实。",
                       章节=chapter, 场景任务=scenes(book['plan']['chapters'][number-1]),
                       前文状态=memory(revision,book['plan'],number),
                       JSON_CONTRACT={"facts":[{"kind":"event/knowledge/relationship/character_speech/foreshadowing/item",
                       "content":"事实或说法", "quote":"逐字原文", "paragraph":1,"entities":["人物姓名"],
                       "subject":"谁","action":"做了什么或获知什么","object":"对象","time":"原文时间",
                       "before":"变化前","after":"变化后","event_mode":"occurrence/recall/claim/uncertain","learned_via":"知情来源","scene_id":"场景编号","depends_on":[1],
                       "temporal_scope":"current/past/future/unknown",
                       "relations":[{"subject":"完整人物名或我","predicate":"parent_of/sibling_of/spouse_of/knows/holds/related_to",
                           "object":"原文实体名","subject_kind":"person/item/information/place","object_kind":"person/item/information/place","operation":"set/remove"}],
                       "state_changes":[{"entity":"原文实体名","entity_kind":"person/item/information/place",
                           "attribute":"holder/location/status/knowledge/relationship","value":"原文状态或实体名","value_kind":"person/item/information/place",
                           "operation":"set/clear","temporal_scope":"current/past/future/unknown"}]}]})
        payload["任务"] += " 只为原文明确关系和状态填写relations、state_changes，缺证据返回空数组，不填示例占位。姓名使用作者已确认的完整姓名或原文唯一指代；不得凭空增加人物。holder描述物品当前持有人，knowledge描述某人通过明确途径获知某项信息；忘记或撤销用clear。temporal_scope仅在明确为当前发生时用current，回忆、计划和说法不可转成当前状态，故事时间未知留空，不用章节编号猜测时间。"
        degraded=False
        edit_plan=job.get('author_edit_plan') or {}
        scoped=plan_valid(edit_plan,book,revision)
        source_only=bool(job.get('defer_memory_refresh')) or (
            scoped and number in edit_plan.get('local_index_chapters',[])) or (
            bool(job.get('local_review_scope')) and number in job['local_review_scope'])
        try:
            if source_only:
                lines=paragraphs(chapter['text'])
                indices=sorted({0,len(lines)//2,len(lines)-1})
                data=dict(facts=[dict(kind='source_excerpt',content=lines[i][:320],quote=lines[i][:320],paragraph=i+1)
                                 for i in indices])
            else:
                data = self.gateway.structured(job["id"],op,"extract",payload,role="writer")
        except FormatError:
            # Memory extraction is derived data. Preserve verbatim source rather
            # than blocking a valid chapter or inventing replacement facts.
            lines=paragraphs(chapter["text"])
            data={"facts":[dict(kind="source_excerpt",content=p,quote=p) for p in dict.fromkeys([lines[0],lines[-1]])]}
            degraded=True
        lines = paragraphs(chapter["text"])
        facts = []
        for fact in data.get("facts",[]):
            if not isinstance(fact,dict):
                continue
            quote = fact.get("quote","")
            if not isinstance(quote,str):
                degraded=True
                continue
            locations = [i+1 for i,p in enumerate(lines) if quote and quote in p]
            if not locations:
                continue
            reported=fact.get('paragraph')
            if type(reported) is int and reported in locations:
                location=reported
            elif len(locations)==1:
                location=locations[0]
            else:
                degraded=True
                continue  # Ambiguous evidence must not be assigned to the first occurrence.
            facts.append({**fact_fields(fact,number,revision,book['plan'],book['brief']),"chapter":number,"paragraph":location,"status":"pending",
                          "source_revision":revision["id"],"source_hash":digest(chapter["text"])})
        if not facts:
            degraded=True
            for p,index in ((lines[0][:320],1),(lines[-1][-320:],len(lines))):
                if not any(f["quote"]==p for f in facts):
                    facts.append(dict(kind="source_excerpt",content=p,quote=p,chapter=number,paragraph=index,
                                      status="pending",source_revision=revision["id"],source_hash=digest(chapter["text"])))
        def commit(db,current,target):
            if edit_plan:
                stats=current.setdefault('author_edit_refresh_stats',dict(model_chapters=[],local_chapters=[]))
                key='local_chapters' if source_only else 'model_chapters'
                stats[key]=sorted(set(stats[key])|{number})
                if not scoped:
                    reason='人工编辑影响范围已过期，按现有待刷新队列保守处理；不再沿用旧的免费索引或检查复用判断。'
                    warnings=current.setdefault('warnings',[])
                    if reason not in warnings:
                        warnings.append(reason)
                        self.store.event(db,job['id'],'author_edit_scope_fallback',reason=reason)
            # Facts are derived metadata; create an immutable version instead of mutating source.
            retained=[f for f in revision["facts"] if f.get("chapter") != number or
                      (f.get("status") in {"author_confirmed","rejected","character_speech"} and
                       valid_fact({**f, "status":"pending"}, revision["chapters"]))]
            confirmed_quotes={f.get("quote") for f in retained if f.get("chapter")==number}
            def new_graph_proposal(f):
                if not (f.get("relations") or f.get("state_changes")):
                    return False
                prior=[p for p in retained if p.get("chapter")==number and p.get("quote")==f.get("quote")]
                # Enrich a legacy confirmed quotation only as a NEW pending
                # proposal. Never inherit approval, speech or rejected status.
                return bool(prior) and all(p.get("status")=="author_confirmed" and
                    not p.get("relations") and not p.get("state_changes") for p in prior)
            combined = retained + [f for f in facts if f.get("quote") not in confirmed_quotes or new_graph_proposal(f)]
            if source_only or (edit_plan and degraded):
                target['memory_dirty']=True
                target['memory_dirty_chapters']=sorted(set(target.get('memory_dirty_chapters',[]))|{number})
                self.store.event(db,job['id'],'local_source_indexed',chapter=number,semantic_refresh='deferred')
            elif target.get('memory_dirty_chapters'):
                target['memory_dirty_chapters']=[n for n in target['memory_dirty_chapters'] if n!=number]
                target['memory_dirty']=bool(target['memory_dirty_chapters'])
            rev = self.store.revision(db,target,revision["chapters"],combined,job["id"],revision["complete"])
            change(current,revision=rev["id"], stage=current.pop("after_extract", "write"))
            if current.get("refresh_queue"):
                queue=current["refresh_queue"][1:]
                current["refresh_queue"]=queue
                if queue:
                    change(current,stage="extract",extract_chapter=queue[0])
                else:
                    current["stage"]=current.pop("refresh_after","write")
                    target["memory_dirty"]=bool(target.get('memory_dirty_chapters'))
            if degraded:
                self.store.event(db,job["id"],"memory_degraded",chapter=number,reason="已排除不可核验条目；无有效事实时使用原文摘录")
                current.setdefault("warnings",[]).append(f"第{number}章部分故事状态未能可靠提取，已排除无效项，必要时保留原文摘录；请留意后续连贯性。")
            return {"revision":rev["id"]}
        self.store.node_commit(job["id"],op,commit)
        return state

