from __future__ import annotations
import re
import math
from ..primitives import Conflict, digest
from ..lifecycle import change
from ..story import scenes, perspective
from ..control import chars, writing_units, candidate_score, chapter_limits, rolling_length_budget, soft_length_outlier
from ..runtime_helpers import join_fragment, collapse_loops, strip_prefix_replay, tail_after_anchor, bounded_paragraphs, generation_loop


class WritingStage:
    def write(self, state):
        job, book, revision = self.load(state)
        number = len(revision["chapters"]) + 1
        if number > len(book["plan"]["chapters"]):
            self.store.update_job(job["id"], stage="review")
            return state
        from ..editorial import plan_problems
        if problems := plan_problems(book.get('plan'), book['brief']):
            raise Conflict('大纲核心结果尚未完成前提检查：' + '；'.join(problems))
        chapter = book["plan"]["chapters"][number-1]
        op = f"{job['id']}:write:{number}:{digest(book['plan'])}:{revision.get('id','empty')}"
        if self.store.operation(op):
            return state
        payload = self.context(job, book, revision,number)
        scene_tasks = scenes(chapter)
        # A full future outline encourages the model to finish the whole story in each chapter.
        payload['大纲']={k:v for k,v in book['plan'].items() if k!='chapters'}
        if number < len(book['plan']['chapters']):
            payload['大纲'].pop('ending',None)
        payload['全篇位置']=dict(current=number,total=len(book['plan']['chapters']),
            本章开始=scene_tasks[0].get('before','承接上一章'),本章结束=scene_tasks[-1].get('after',chapter['goal']),
            后续推进='后续章节尚未发生，当前片段不得提前完成其他场景或章节')
        payload['作者要求']={k:v for k,v in book['brief'].items() if k not in {'target_chars','chapter_count'}}
        payload.update(当前章节=chapter, 上章结尾=revision["chapters"][-1]["text"][-1500:] if revision["chapters"] else "",
                       场景任务=scene_tasks, 已发生事件不得重演=payload['分类故事状态'].get('event',[]),
                       任务=f"只写第{number}章正文，当前章约{chapter['target_chars']}字（不是全篇字数）。不加导语、章号、解释或审稿意见。按本章场景推进，不复述上一章；结束状态是：{scene_tasks[-1].get('after',chapter['goal'])}。写到此处就结束，不写下一章事件，不提前实现后续章节的结局或总结全篇。已有章节原文进展优先于过时大纲；若本章计划事件已经发生，写它的新执行或后果，不能再次作出同一决定。伤势、位置、证据日期和信息来源要承接前文。现实结果需有前提，不能凭反派失态直接确诊、定罪或分走全部财产。最后一章按作者结局完成。",
                       OUTPUT_CONTRACT="纯正文。完成本章后在独立末行输出 <CHAPTER_END>；未完成不得输出此标记。")
        units=writing_units(chapter,book['brief'],job['snapshot']['profiles']['writer']['max_output'])
        saved=job.get('writing_state') or {}
        if saved and saved.get('operation')!=op:
            raise Conflict('场景推进依据已变化，片段已保留，请先处理计划或版本冲突')
        index=saved.get('next_unit',0)
        prefix=saved.get('text','')
        # A plan created before the short-story scene-capacity fix may have
        # split a 1,000–1,200-character chapter into two artificial units.
        # Recompiled units are now one transaction; resume on that unit while
        # retaining the saved prefix instead of indexing past the new list.
        if units and index >= len(units):
            index=len(units)-1
        unit=units[index]
        scene=unit['scene']
        future_targets=[u['target_chars'] for u in units[index+1:]] + [
            c.get('target_chars', 0) for c in book['plan']['chapters'][number:]
        ]
        ledger=rolling_length_budget(revision,book,number,prefix,unit['target_chars'],future_targets)
        if ledger['hard_exhausted'] and ledger['generation_target_chars'] <= 0:
            raise Conflict('全文篇幅预算不足以保留后续章节；已保存当前正文，请先调整篇幅或章节计划')
        generation_target=ledger['generation_target_chars'] or unit['target_chars']
        generation_unit={**unit,'generation_target_chars':generation_target}
        unit_context={**unit,'scene':{k:v for k,v in scene.items() if k!='target_chars'}}
        payload.update(当前章节={k:v for k,v in chapter.items() if k not in {'scenes','scene_tasks','target_chars'}},
            场景任务=[unit_context['scene']],当前场景=unit_context,已生成本章=prefix,
            已完成场景记录=saved.get('records',[]),
            已发生事件不得重演=payload.get('已发生事件不得重演',[])+saved.get('records',[]),
            本章分段=dict(number=index+1,total=len(units),target_chars=unit['target_chars'],generation_target_chars=generation_target,beats=unit.get('beats',[]),scenes=[scene]),
            滚动篇幅预算=ledger,
            任务=f"只写第{number}章当前场景片段，计划约{unit['target_chars']}字，本次建议写{generation_target}字，软范围为{ledger['soft_min_chars']}–{ledger['soft_max_chars']}字。已生成正文中的完整段落已经发生，严禁复制、改写或重新解释；必须从它的最后状态继续推进。按节拍顺序完成当前场景，每个节拍只推进一次动作、信息、关系或后果；只完成当前事件，不写下一场景、导语、章号或全篇总结。临近目标及时收束，保留必要动作与信息，不反复解释心理来填篇幅。" + perspective(book['brief'], book['plan']),
            OUTPUT_CONTRACT='纯正文，完整结束后末行输出SCENE_END。')
        if unit['parts']>1 and unit['part']<unit['parts']:
            payload['任务']+=f" 当前是本场景第{unit['part']}/{unit['parts']}片段，推进事件过程到明确中间状态，暂不实现本场景最终结果；下一片段从此中间状态继续。SCENE_END表示当前片段完整，不代表整场景已经完成。"
        candidates=[]
        chapter_min, chapter_max = chapter_limits(book['brief'])
        strict_min = unit.get('strict_min_chars') if unit.get('strict_min_chars') is not None else (chapter_min if unit.get('chapter_end') else None)
        strict_max = unit.get('strict_max_chars') if unit.get('strict_max_chars') is not None else (chapter_max if unit.get('chapter_end') else None)
        output_target = strict_max or generation_target
        if strict_min is None:
            # Without per-chapter limits, let a natural scene finish. The
            # global project cap is enforced during review, not by truncating prose.
            allocation=max(512,min(job['snapshot']['profiles']['writer']['max_output'],math.ceil(output_target*2.2)+400))
        else:
            # Chinese prose often consumes more than one output token per
            # visible character.  The old 1.12x allocation cut a 1,200-char
            # chapter off around 1,000 chars before the closing scene marker.
            # Reserve room for punctuation, paragraph breaks and SCENE_END;
            # the character gate still decides whether the completed text is
            # within the 1,000–1,200 Skill range.
            allocation=max(768,min(job['snapshot']['profiles']['writer']['max_output'],math.ceil(output_target*2.0)+300))
        if strict_min is not None:
            payload['本章硬字数范围' if unit.get('chapter_end') else '当前节拍建议范围'] = dict(
                min_chars=strict_min, max_chars=strict_max,
                instruction='合并后的本章必须落在硬范围内；当前节拍只作为写作参考，不要用摘要或重复心理凑字数。')
        for candidate in range(2):
            text,complete='',False
            candidate_payload=dict(payload)
            if candidate:
                candidate_payload['替代原因']=dict(实际字数=chars(candidates[0]['text']),目标=generation_target,
                    instruction='生成一个独立的当前场景替代稿，修正超长、机械重复或视角线索；仍只完成本场景，不沿用错误稿。')
            for part in range(3):
                response=self.gateway.call(job['id'],f'{op}:unit{index}:candidate{candidate}:part{part}',
                    'write',candidate_payload,max_output=allocation)
                fragment=response['text'].strip()
                fragment=re.sub(r'^```(?:text|markdown)?\s*\n|\n```$','',fragment).strip()
                fragment=re.sub(rf'^\s*(?:{number}|第{number}章)\s*\n','',fragment).strip()
                fragment=re.sub(r'(?:<SCENE_END>|SCENE_END|<CHAPTER_END>|CHAPTER_END)\s*$','',fragment).strip()
                replay_notice=None
                replay_tail=strip_prefix_replay(prefix,fragment) if prefix else None
                if replay_tail is not None:
                    if replay_tail.strip() and chars(replay_tail)>=80:
                        # Keep only new prose after the repeated prefix.
                        fragment=replay_tail.strip()
                    else:
                        # The whole response was a replay. Do not append it;
                        # spend the next bounded continuation call on the
                        # actual next state instead.
                        fragment=''
                        replay_notice='上一响应重复了已完成片段，已作废。只能从前文最后一句继续，禁止再次输出前文任何段落；必须推进新的动作、信息或后果。'
                text=join_fragment(text,fragment).strip() if text else fragment
                complete=response.get('finish_reason')=='stop' and bool(re.search(r'[。！？.!?][”\"’\']?$',text)) and not re.search(r'“[^”]*$',text)
                self.store.update_job(job['id'],partial=dict(chapter=number,scene=unit['id'],text=prefix+'\n'+text,complete=False))
                if generation_loop(text) or (candidate_score(text,complete,generation_unit,book,prefix)[0]==1 and complete):
                    break
                if complete and text:break
                candidate_payload={**candidate_payload,'已生成正文':prefix+'\n'+text,
                    '任务':replay_notice or f'从当前场景准确断点继续，剩余约{max(1,generation_target-chars(text))}字，不重写已生成内容；写至当前片段结束，完整句子后输出SCENE_END。'}
            score=candidate_score(text,complete,generation_unit,book,prefix)
            if text and text in prefix and chars(text)>=50:
                score=(score[0],1,*score[2:])
            candidates.append(dict(text=text,complete=complete,score=score))
            # Only one alternative for a concrete defect; ordinary truncation
            # uses the bounded continuations above, not another restart loop.
            risky=score[0] or score[1] or score[2] or score[3] or score[4] or score[6]
            if not risky or (not complete and not generation_loop(text)):break
        choice=min(range(len(candidates)),key=lambda i:candidates[i]['score'])
        if len(candidates)==2 and candidates[0]['text']!=candidates[1]['text'] and all(c['complete'] and c['score'][:4]==(0,0,0,0) for c in candidates):
            selected=self.gateway.structured(job['id'],op+f':unit{index}:select','scene_select',dict(
                作者要求=book['brief'],本次要求=job['instruction'],当前场景=unit,前文末尾=prefix[-1200:] or payload['上章结尾'],
                已发生事件=payload['已发生事件不得重演'],
                候选=[dict(index=i,text=c['text'],actual_chars=chars(c['text'])) for i,c in enumerate(candidates)],
                任务='比较当前场景的两个候选，优先当前事件与结束状态、叙述者可知信息、没有重演旧事件、目标篇幅。不得只选更华丽的文字。quote必须来自所选候选，不猜测未发生的后文。',
                JSON_CONTRACT=dict(selected=0,quote='所选候选逐字原文',reason='比较结果')),role='editor')
            pick=selected.get('selected');quote=selected.get('quote')
            if type(pick) is int and 0<=pick<2 and isinstance(quote,str) and quote and quote in candidates[pick]['text'] and candidates[pick]['score'][:4]<=candidates[choice]['score'][:4] and candidates[pick]['score'][5]<=candidates[choice]['score'][5]+.1:
                choice=pick
        chosen=candidates[choice]
        original_chosen=dict(chosen)
        length_repair_attempted=False
        chosen_actual=chars(chosen['text'])
        soft_outlier=(generation_target >= 500 and not chosen['score'][6] and
                      soft_length_outlier(chosen_actual,generation_target))
        if chosen['score'][6] or soft_outlier:
            length_repair_attempted=True
            chapter_min, chapter_max = chapter_limits(book['brief'])
            repair_min = unit.get('strict_min_chars') if unit.get('strict_min_chars') is not None else (
                max(1,chapter_min-chars(prefix)) if chapter_min is not None and unit.get('chapter_end') else ledger['soft_min_chars'])
            repair_max = unit.get('strict_max_chars') if unit.get('strict_max_chars') is not None else (
                max(1,chapter_max-chars(prefix)) if chapter_max is not None and unit.get('chapter_end') else ledger['soft_max_chars'])
            trim_payload = dict(payload)
            trim_payload['待压缩正文'] = chosen['text']
            trim_payload['任务'] = (
                f'将下面这段第{number}章当前场景调整到{repair_min}–{repair_max}个有效字符。'
                '保留本章已经发生的核心事件、人物选择、因果后果和结尾状态；删除重复对白、重复心理和空泛解释。'
                '过短时只补足必要动作、信息或后果，不增加环境描写、外貌描写或支线。不得用摘要代替场景，不得提前写后续章节。只返回完整正文，必须以完整句子和闭合引号结束。'
            )
            trim_payload['OUTPUT_CONTRACT'] = '纯正文，严格控制在指定字数范围内，不要标题、解释或审稿意见。'
            repaired = self.gateway.call(
                job['id'], f'{op}:unit{index}:length_repair', 'repair', trim_payload,
                role='editor', max_output=max(2048, allocation),
            )['text']
            repaired = re.sub(r'^```(?:text|markdown)?\s*\n|\n```$', '', repaired.strip()).strip()
            repaired = re.sub(rf'^\s*(?:{number}|第{number}章)\s*\n', '', repaired).strip()
            repaired = re.sub(r'(?:<SCENE_END>|SCENE_END|<CHAPTER_END>|CHAPTER_END)\s*$', '', repaired).strip()
            repaired_complete = bool(repaired) and bool(re.search(r'[。！？.!?][”"’\']?$', repaired)) and not re.search(r'“[^”]*$', repaired)
            repaired_score = candidate_score(repaired, repaired_complete, generation_unit, book, prefix)
            repaired_actual=chars(repaired)
            repaired_soft=soft_length_outlier(repaired_actual,generation_target)
            if repaired_complete and not any(repaired_score[i] for i in range(3)) and not repaired_score[6] and not repaired_soft:
                chosen = dict(text=repaired, complete=True, score=repaired_score)
            else:
                # Never let an editor's failed length repair replace a safer
                # writer candidate.  The full-chapter repair stage can handle
                # a bounded, complete candidate later; an overlong or repeated
                # editor response must not become the new source text.
                chosen=original_chosen
        # If a continuation repeatedly replayed the saved prefix, ask the
        # editor for one bounded bridge instead of retrying the same full
        # scene. The bridge contains only new prose after the last sentence;
        # it is still subject to the ordinary duplicate, POV and length gates.
        chapter_min, chapter_max = chapter_limits(book['brief'])
        prefix_actual=chars(prefix)
        if prefix and chapter_min is not None and prefix_actual < chapter_min and (not chosen['text'] or chosen['score'][1]):
            bridge_payload=dict(payload)
            bridge_payload['已完成本章']=prefix
            bridge_payload['任务']=(f'前文已经完成{prefix_actual}字。只补写从前文最后一句之后开始的新动作、信息或后果，补足到本章至少{chapter_min}字，最多补到{chapter_max}字。'
                '严禁重复前文任何段落、对白、心理或事件；不要重写整章，不要输出前文，不要写标题、解释或审稿意见。只返回新增正文，必须以完整句子结束。')
            bridge_payload['OUTPUT_CONTRACT']='只返回接在已完成正文后面的新增纯正文，不得重复已完成正文。'
            bridge=self.gateway.call(job['id'],op+f':unit{index}:bridge','repair',bridge_payload,role='editor',max_output=max(1024,allocation//2))['text']
            bridge=re.sub(r'^```(?:text|markdown)?\s*\n|\n```$','',bridge.strip()).strip()
            bridge=re.sub(r'(?:<SCENE_END>|SCENE_END|<CHAPTER_END>|CHAPTER_END)\s*$','',bridge).strip()
            bridge_tail=strip_prefix_replay(prefix,bridge)
            if bridge_tail is None:
                bridge_tail=tail_after_anchor(prefix,bridge) or bridge
            remaining_max=max(1,(chapter_max or prefix_actual+chars(bridge_tail))-prefix_actual)
            bridge_tail=bounded_paragraphs(bridge_tail,remaining_max)
            bridge_complete=bool(bridge_tail) and bool(re.search(r'[。！？.!?][”\"’\']?$',bridge_tail)) and not re.search(r'“[^”]*$',bridge_tail)
            bridge_score=candidate_score(bridge_tail,bridge_complete,generation_unit,book,prefix)
            bridge_actual=chars(prefix+'\n'+bridge_tail if bridge_tail else prefix)
            if bridge_complete and not bridge_score[1] and chapter_min <= bridge_actual <= (chapter_max or bridge_actual):
                chosen=dict(text=bridge_tail,complete=True,score=bridge_score)
        if chosen['score'][1]:
            # Remove deterministic mechanical loops before rejecting the
            # scene, even when the provider marked the duplicated response as
            # ``length``.  A repeated response can contain a complete first
            # copy followed by a truncated second copy, so waiting for the
            # original completion flag would discard the usable first copy.
            cleaned=collapse_loops(chosen['text'], allowed_quotes=(), protected_quotes=())
            cleaned_complete=bool(cleaned) and bool(re.search(r'[。！？.!?][”"’\']?$',cleaned)) and not re.search(r'“[^”]*$',cleaned)
            cleaned_score=candidate_score(cleaned,cleaned_complete,generation_unit,book,prefix)
            if cleaned and len(cleaned)<len(chosen['text']) and not cleaned_score[1]:
                chosen=dict(text=cleaned,complete=cleaned_complete,score=cleaned_score)
        final_actual=chars(chosen['text'])
        final_soft_outlier=(not chosen['score'][6] and soft_length_outlier(final_actual,generation_target))
        length_pending=bool(chosen['score'][6] or final_soft_outlier)
        # A complete scene that misses the chapter range is still a usable
        # story transaction.  Keep it with an explicit length warning so the
        # full-chapter review/compression pass can fix it; only incomplete,
        # duplicated or POV-invalid prose is rejected at this boundary.
        if not chosen['complete'] or any(chosen['score'][i] for i in range(3)):
            reasons=[]
            if not chosen['complete']:
                reasons.append('正文未完整收束')
            if chosen['score'][1]:
                reasons.append('检测到重复段落')
            if chosen['score'][2]:
                reasons.append('检测到视角线索')
            if chosen['score'][6]:
                minimum, maximum=chapter_limits(book['brief'])
                minimum = unit.get('strict_min_chars') if unit.get('strict_min_chars') is not None else minimum
                maximum = unit.get('strict_max_chars') if unit.get('strict_max_chars') is not None else maximum
                actual=chars((prefix+'\n' if prefix and chosen['text'] else prefix)+chosen['text'])
                reasons.append(f'本章实际{actual}字，要求{minimum}–{maximum}字')
            raise Conflict('当前场景验收未通过：'+'；'.join(reasons)+'。片段与响应已保留，不会把残稿标成完成')
        text=prefix+'\n'+chosen['text'] if prefix else chosen['text']
        spans=saved.get('spans',[])+[dict(id=unit['id'],scene_id=scene['id'],start=len(prefix)+int(bool(prefix)),end=len(text),
            hash=digest(chosen['text']),information_source=scene.get('information_source','unspecified'),
            location=scene.get('location',''),narrator_present=scene.get('narrator_present'),source_evidence=scene.get('source_evidence',''))]
        records=saved.get('records',[])+[dict(id=unit['id'],scene_id=scene['id'],event=scene.get('event',''),
            before=scene.get('before',''),after=scene.get('after',''),new_information=scene.get('new_information',''),
            text_hash=digest(chosen['text']),status='committed')]
        def commit(db, current, target):
            if current["revision"] != job["revision"]:
                raise Conflict("写作期间正文版本发生变化")
            current['scene_progress']=dict(chapter=number,id=unit['id'],done=index+1,total=len(units))
            if chosen['score'][3] or chosen['score'][4] or length_pending:
                current.setdefault('warnings',[]).append(
                    f'第{number}章场景 {unit["id"]} 实际篇幅偏离滚动目标，已保存完整片段，后续全文审稿会处理。')
            self.store.event(db,job['id'],'scene_completed',chapter=number,scene=unit['id'],selected=choice,
                candidates=[dict(chars=chars(c['text']),complete=c['complete'],score=c['score']) for c in candidates])
            if index+1<len(units):
                change(current,writing_state=dict(operation=op,next_unit=index+1,text=text,spans=spans,records=records,length_budget=ledger),
                    partial=dict(chapter=number,text=text,complete=False))
                return {'scene':unit['id']}
            minimum, maximum = chapter_limits(book['brief'])
            length_meta=dict(target_chars=chapter['target_chars'], actual_chars=chars(text),
                             min_chars=minimum, max_chars=maximum,
                             candidate_attempts=len(candidates),
                             length_repair_attempted=length_repair_attempted,
                             generation_target_chars=generation_target,
                             rolling_budget=ledger,
                             soft_outlier=final_soft_outlier,
                             chapter_range_pending=length_pending)
            chapters = revision['chapters']+[dict(number=number,text=text,complete=True,scene_spans=spans,scene_records=records,
                                                  length=length_meta)]
            rev=self.store.revision(db,target,chapters,revision['facts'],job['id'])
            change(current,revision=rev['id'],stage='extract',extract_chapter=number,partial=None,writing_state=None)
            return {'revision':rev['id']}
        # Include the compiled unit count in the idempotency key. A legacy
        # plan may have committed ``unit0`` as an intermediate half-scene;
        # after the short-story capacity fix the same unit is the whole
        # chapter and must execute a new final-chapter commit.
        self.store.node_commit(job['id'],op+f':unit{index}:commit:u{len(units)}',commit)
        return state

