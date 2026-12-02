from __future__ import annotations
import re
from ..primitives import Conflict, digest
from ..lifecycle import change
from ..gateway import FormatError
from ..quality import repair_targets, locate_before, locate_patch, shortened_names, requested_name_restorations, advisory_issue, pov_patch_guard, bind_current_issues, add_patch_span
from ..story import valid_fact, perspective, narrator_name
from ..control import chars, length_report, chapter_limits
from ..runtime_helpers import collapse_loops
from ..repair_policy import (chapter_instruction, scoped_issues, normalize_dialogue_quotes, whole_requested,
                             quote_errors, revision_outcome)
from ..repair_brief import edit_requests, aligned_task, aggregate_checks
from ..repair_references import RepairReferences
from ..revision_safety import mechanical_report, source_context, causal_requests, fact_proof
from ..efficiency import stalled, record_progress
from ..repetition import deliberate_repeat
from ..review_stopping import (begin_round, round_marker, note_local_progress,
                              no_round_progress, stop as stop_review)


class RevisionStage:
    def repair(self,state):
        job,book,revision = self.load(state)
        queue = job.get("repair_queue", [])
        if not queue:
            if no_round_progress(job, book, revision):
                stop_review(self, job, book, revision, 'no_verified_progress')
                return state
            self.store.update_job(job["id"],stage="review")
            return state
        if (job.get('automatic_round') or {}).get('marker') != round_marker(job, book):
            begin_round(job, book, revision)
            self.store.update_job(job['id'], automatic_round=job['automatic_round'], automatic_stop=None)
        number = queue[0]
        if number==0:
            from ..metadata_repair import repair_metadata
            return repair_metadata(self,state,job,book,revision)
        chapter = revision["chapters"][number-1]
        op = f"{job['id']}:repair:{job['round']}:{number}:{revision['id']}"
        supplement = number in job.get('supplement_scope', [])
        if supplement:
            op += f":supplement:{job['supplement_attempts'][str(number)]}"
        issues = [i for i in job["issues"] if i.get("chapter") == number and (i["status"] == "confirmed" or i.get("origin")=="author")]
        issues = bind_current_issues(issues, revision)
        advisory_ids={i['id'] for i in issues if advisory_issue(i) or (
            i.get('origin')!='author' and i.get('category')=='重复' and i.get('quote') and
            deliberate_repeat(chapter['text'],i['quote'],job['instruction']))}
        if advisory_ids:
            def discard_advisory(db,current,target):
                for owner in (current,target):
                    owner['issues']=[dict(i,status='dismissed',advisory=True) if i['id'] in advisory_ids else i
                        for i in owner.get('issues',[])]
                if not any(i['id'] not in advisory_ids for i in issues):
                    current['repair_queue']=queue[1:]
                self.store.event(db,job['id'],'repair_preferences_skipped',chapter=number,issues=sorted(advisory_ids))
                return {'skipped_preferences':sorted(advisory_ids)}
            self.store.node_commit(job['id'],op+':advisory',discard_advisory)
            return state
        if supplement and any(i.get('origin')=='author' for i in issues):
            issues = [i for i in issues if i.get('origin')=='author']
        retained={(i.get('quote'),i.get('category')) for i in book.get('retained_issues',[])}
        issues=[i for i in issues if i.get('origin')=='author' or (i.get('quote'),i.get('category')) not in retained]
        if not issues:
            def skip_retained(db,current,target):
                current['repair_queue']=queue[1:]
                return {'skipped':'no_active_issue'}
            self.store.node_commit(job['id'],op+':skip',skip_retained)
            return state
        blocked = [i for i in issues if stalled(job,book,revision,i)]
        if blocked:
            remaining = [i for i in issues if i not in blocked]
            if not remaining:
                def skip_stalled(db,current,target):
                    current['repair_queue'] = queue[1:]
                    current.setdefault('failed_repairs', {})[str(number)] = dict(chapter=number, issues=issues,
                        stalled=True, reason='同一问题连续两次未取得有效修订进展，已停止自动重试；请核对候选或提出新的定向要求')
                    current['notice'] = f'第{number}章修订停滞，保留候选和未解决问题，不再重复调用。'
                    self.store.event(db,job['id'],'repair_stalled',chapter=number,issues=[i['id'] for i in blocked])
                    return {'skipped':'stalled'}
                self.store.node_commit(job['id'],op+':stalled',skip_stalled)
                return state
            issues = remaining
        names=shortened_names(issues,book,job['instruction'])
        names.update(requested_name_restorations(book,job['instruction']))
        restored=chapter['text']
        for old,new in names.items():restored=restored.replace(old,new)
        if restored!=chapter['text']:
            def restore_names(db,current,target):
                if current['revision']!=revision['id'] or (target['candidate'] or target['accepted'])!=revision['id']:
                    raise Conflict('姓名校对依据已变化')
                current['verification_targets']=repair_targets(current.get('verification_targets',[]),[i for i in issues if i.get('category')=='称谓'],number,revision)
                chapters=list(revision['chapters']);chapters[number-1]={**chapter,'text':restored}
                rev=self.store.revision(db,target,chapters,[f for f in revision['facts'] if f.get('chapter')!=number],job['id'],revision['complete'])
                change(current,revision=rev['id'],stage='extract',extract_chapter=number,after_extract='repair')
                note_local_progress(current, number, restored, 'canonical_names')
                self.store.event(db,job['id'],'canonical_names_restored',chapter=number,names=names)
                return {'revision':rev['id']}
            self.store.node_commit(job['id'],op+':names',restore_names)
            return state
        issues=[i for i in issues if not (i.get('category')=='称谓' and any(old in i.get('quote','') and old not in chapter['text'] for old in names))]
        protected=[i.get('quote') for i in book.get('retained_issues',[]) if i.get('quote')]
        cleaned=collapse_loops(chapter["text"],
            allowed_quotes=[i.get('quote') for i in issues if i.get('category')=='重复'],
            protected_quotes=protected)
        if cleaned != chapter["text"]:
            def remove_loop(db,current,target):
                if current['revision']!=revision['id'] or (target['candidate'] or target['accepted'])!=revision['id']:
                    raise Conflict('修订依据已变化，保留原文')
                if any(chapter['text'].count(i['quote'])!=cleaned.count(i['quote']) for i in target.get('retained_issues',[]) if i.get('quote')):
                    return {'skipped':'author_retained'}
                current["verification_targets"] = repair_targets(current.get("verification_targets", []), issues, number, revision)
                chapters=list(revision["chapters"])
                chapters[number-1]={**chapter,"text":cleaned}
                rev=self.store.revision(db,target,chapters,[f for f in revision["facts"] if f.get("chapter")!=number],job["id"],revision["complete"])
                change(current,revision=rev["id"],stage="extract",extract_chapter=number,after_extract="repair")
                note_local_progress(current, number, cleaned, 'exact_loop_removed')
                fixed = {i['id'] for i in issues if i.get('category') == '重复'
                    and i.get('origin') != 'author' and i.get('quote')
                    and chapter['text'].count(i['quote']) >= 3 and cleaned.count(i['quote']) == 1}
                for owner in (current, target):
                    owner['issues'] = [dict(i, status='resolved', local_resolution='exact_loop_removed')
                        if i['id'] in fixed else i for i in owner.get('issues', [])]
                if fixed and all(i['id'] in fixed for i in issues):
                    current['repair_queue'] = queue[1:]
                self.store.event(db,job["id"],"exact_loop_removed",chapter=number,before=len(chapter["text"]),after=len(cleaned))
                return {"revision":rev["id"]}
            self.store.node_commit(job["id"],op+":exact-loop",remove_loop)
            return state
        payload = self.context(job,book,revision,number)
        instruction = chapter_instruction(job['instruction'], number)
        payload['本次要求'] = instruction
        payload['大纲']={k:v for k,v in book['plan'].items() if k not in {'chapters','lead'}}
        if number<len(book['plan']['chapters']):payload['大纲'].pop('ending',None)
        payload['作者保留的原文']=[q for q in protected if q in chapter['text']]
        payload['上轮未应用原因']=[w for w in job.get('warnings',[]) if f'第{number}章' in w][-3:]
        focused_issues = scoped_issues(issues, job['instruction'], number)
        requests = edit_requests(focused_issues, instruction, number)
        references=RepairReferences(requests)
        public_issues=[dict(next(i for i in focused_issues if i['id']==next(r['issue_id'] for r in requests
            if r['id']==members[0])),id=alias) for alias,members in references.members.items()]
        immutable_context=source_context(revision,number,instruction,focused_issues)
        task = aligned_task(number, book['plan']['chapters'][number-1], references.public)
        payload['修订任务'] = references.public
        source_baseline=chapter['text']
        if job.get('workflow_input_revision'):
            initial=self.store.get('revisions',job['workflow_input_revision'])
            source_baseline=next(c['text'] for c in initial['chapters'] if c['number']==number)
        if any(i.get('category') in {'视角','称谓'} for i in issues):
            payload['原稿已有来源依据']=[p for p in source_baseline.splitlines() if re.search(r'告诉我|听说|新闻|报道|录音|我猜|我推测',p)]
            payload['程序需核对的视角风险']=pov_patch_guard(source_baseline,chapter['text'],narrator_name(book['brief'],book['plan']),source_baseline)
        payload['当前段落定位']=[dict(paragraph=i+1,text=p) for i,p in enumerate(
            [p.strip() for p in chapter['text'].splitlines() if p.strip()])]
        payload['当前章节段落总数']=len(payload['当前段落定位'])
        payload['本次已授权纠正的事实']=list(dict.fromkeys(r['instruction'] for r in references.public if r.get('kind')=='change'))
        payload['未改动的相邻章节依据']=immutable_context
        payload['原稿可计算问题']=mechanical_report(chapter['text'],chapter['text'],
            revision['chapters'][number-2]['text'] if number>1 else '',instruction)['failures']
        payload['旧章节计划（仅作参考）'] = {k:v for k,v in book['plan']['chapters'][number-1].items()
            if k in {'number','goal','information','connection'}}
        edit_instructions=[{**i,'suggestion':'仅用现有可见、可闻信息修正越界叙述；不得添加我猜、转述或证人来保留不可能知道的细节。'} if i.get('category')=='视角' and i.get('origin')!='author' else i for i in public_issues]
        payload.update(当前章节={k:chapter[k] for k in ('number','text','complete') if k in chapter}, 本章任务=task, 编辑意见=edit_instructions,
            后续章节专属任务=[c['goal'] for c in book['plan']['chapters'][number:]],
            修订验收=[dict(issue_id=i['id'],原问题=i.get('reason',''),
                必须做到=('删除重复演出的旧事件，保留其第一次发生及结果；不能只换措辞重新演一遍。只推进本章尚未完成的新信息或后果。' if i.get('category')=='重复' else
                          '删除我不可能见闻的具体场景细节，保留我能见闻的关键事件；不能只加我或我猜掩盖全知场景，也不能凭空补充转述、猜测情节或动机。' if i.get('category')=='视角' else
                          '恢复作者确认的完整姓名，不沿用误写或擅自缩略的名字；不是新增人物。' if i.get('category')=='称谓' else '修正原问题，保留作者要求和无关段落。')) for i in public_issues],
            前章结尾=revision["chapters"][number-2]["text"][-600:] if number>1 else "",
            后章开头=revision["chapters"][number]["text"][:600] if number<len(revision["chapters"]) else "",
            当前章节哈希=digest(chapter["text"]),
            叙述要求=perspective(book['brief'],book['plan']),
            任务="执行本次作者明确要求并修正有效问题。作者本次明确要求优先于旧设定；未获本次要求授权的人物身份、核心动机、结局及无关章节必须保留。使用最小段落补丁，原文范围必须来自当前章节。不能使用省略、摘要或占位代替正文。protected_change仅指未经作者本次要求授权的核心改动。",
            JSON_CONTRACT={"patches":[{"request_ids":["对应的修订任务id"],"before_evidence":{"chapter":number,"paragraph":1,"paragraph_end":1},"after":"替换正文；删除时明确返回空字符串"}],
                           "replacement":"仅整章篇幅失衡时填完整新正文，否则为空", "source_hash":"替换整章时填当前章节哈希", "protected_change":False})
        payload['任务'] += ' 按修订任务逐项给出有实际变化的补丁，request_ids只用给出的r1、r2等短编号。相同问题已合并，不要漏项或重复修改同一位置。before_evidence用当前段落定位中的整数起止编号选择连续原文，程序从本次请求的当前正文中逐字取出，不要复制长段before。after必须是字符串，删除完整无来源场景时after为空字符串；删除本身就是修改，不需要编造转述或过渡来交代已删除的信息。保留约束单独遵守，不要复制未修改的段落凑补丁。未能处理的任务用unresolved_requests列出request_id和具体原因。'
        payload['任务'] += ' 重复片段用paragraph与paragraph_end指定当前段落范围，before仍须逐字匹配该范围；编号不能替代原文校验。称谓、人称修改须核对整段和相邻段落，不能留下我与指向我的她混用，不能把他人的她机械改成我。'
        payload['任务'] += (' 修改后必须同时满足未改动的前章事实。时间错误要计算并修正实际数值，不能只删星期或日期词；'
            '物品仍在封存处时，不能改成早已在另一个地方，若使用另一件已有或允许引入的物品必须明确区别。'
            '已送往外地且未退回的物品不能仍在原处，不补造新地址抵消前文。'
            '补丁前后相邻原文已写过的动作和结尾不能再复制，改完对照完整本章检查。')
        payload['JSON_CONTRACT']['unresolved_requests'] = [dict(request_id='未处理的修订任务id',reason='为什么无法在授权范围内完成')]
        length_issues=[i for i in issues if i.get('category')=='篇幅' and i.get('origin')!='author']
        compression_plan=None
        target_chars=next((i['repair_target_chars'] for i in length_issues if type(i.get('repair_target_chars')) is int),book["plan"]["chapters"][number-1]["target_chars"])
        if length_issues and (target_chars >= 500 or chars(chapter['text']) >= 500):
            try:
                plan_result=self.gateway.structured(job['id'],op+':compression-plan','compression_plan',dict(
                    作者要求=book['brief'],章节任务=book['plan']['chapters'][number-1],
                    当前章节=chapter,实际字数=chars(chapter['text']),目标字数=target_chars,
                    作者保留原文=payload['作者保留的原文'],有效篇幅问题=length_issues,
                    任务='只制定当前章节的篇幅处理清单，不改写正文。优先标出可删除或可压缩的连续原文：重复环境、重复心理、重复回顾、无信息动作。不得标记关键事件、选择、后果、人物身份、伏笔回收或结尾状态。每条quote必须逐字且在当前章节唯一出现。过短时标记可补足的必要动作或信息位置，不得建议环境描写凑字数。',
                    JSON_CONTRACT=dict(segments=[dict(quote='当前章节唯一连续原文',action='delete/shorten/expand',reason='为何影响篇幅且不损害事件',preserve='必须保留的事实或后果')],
                                       protected_events=['必须保留的事件、选择和结尾'],summary='处理顺序')),role='editor')
            except (FormatError, Conflict) as exc:
                plan_result=dict(segments=[],protected_events=[],summary=f'篇幅清单暂不可用：{type(exc).__name__}')
                payload['篇幅压缩计划警告']=str(exc)
            segments=[]
            for segment in plan_result.get('segments',[]) if isinstance(plan_result,dict) else []:
                if not isinstance(segment,dict):
                    continue
                quote=segment.get('quote','')
                action=segment.get('action','')
                if isinstance(quote,str) and quote and chapter['text'].count(quote)==1 and action in {'delete','shorten','expand'}:
                    segments.append(dict(quote=quote,action=action,reason=str(segment.get('reason','')),preserve=str(segment.get('preserve',''))))
            compression_plan=dict(segments=segments,protected_events=[x for x in plan_result.get('protected_events',[]) if isinstance(x,str)] if isinstance(plan_result,dict) and isinstance(plan_result.get('protected_events'),list) else [],summary=str(plan_result.get('summary','')) if isinstance(plan_result,dict) else '')
            payload['篇幅压缩计划']=compression_plan
            payload['任务']+=' 先按篇幅压缩计划处理；未列入计划的段落不要为了凑字数重写。删除项使用空after，shorten项只保留动作、信息和后果，expand项只补足必要推进。'
        actual_chars=len(re.sub(r"\s","",chapter["text"]))
        author_whole=any(i.get('origin')=='author' for i in issues) and whole_requested(instruction)
        whole_allowed=author_whole or bool(length_issues) and (actual_chars<target_chars*.6 or actual_chars>target_chars*1.5) or any(i.get('category')=='视角' and i.get('scope')=='chapter' for i in issues)
        if not whole_allowed:
            payload['JSON_CONTRACT'].pop('replacement', None)
            payload['JSON_CONTRACT'].pop('source_hash', None)
            payload['任务'] += ' 本次仅返回patches、unresolved_requests和protected_change三个字段，禁止返回replacement、source_hash或整章正文。多个问题属于同一无来源连续场景时，把整个场景合为一个删除补丁并关联全部相关request_ids，不能只删除被点名的句子而留下同场景的其他私下细节。'
        if (supplement or job.get('local_review_scope')) and not length_issues:
            whole_allowed = False
            payload['JSON_CONTRACT'] = {'patches':[{'before_evidence':dict(chapter=number,paragraph=1,paragraph_end=1),
                'after':'实际修改后的片段；删除重复片段时为空字符串','request_ids':['对应的修订任务id']}],
                'unresolved_requests':[dict(request_id='未处理的修订任务id',reason='具体障碍')], 'protected_change':False}
            payload['任务'] += (' 本次是失败章节的最后一次定向补救。' if supplement else ' 本次仅修改明确指定的章节。') + '只提交有实际变化的局部patches。逐项处理本章作者要求，before与after不得相同，原样返回不算修改。不输出replacement或source_hash。不要再次抄写整章；只删除确实重复的段落或修正有依据的错误。无法兼顾保留要求时返回空patches，并在unresolved_requests解释原因，不编造情节。'
        if any(i.get('category')=='篇幅' for i in issues) and not whole_allowed:
            payload['篇幅修订']=dict(actual_chars=actual_chars,target_chars=target_chars,delta=target_chars-actual_chars)
            payload['任务']+=f" 本章实际{actual_chars}字，目标约{target_chars}字，需要{'减少' if actual_chars>target_chars else '增加'}约{abs(actual_chars-target_chars)}字。只用局部patch精简冗余或补足本章必要动作和信息；保留必要事件、身份、动机、结局和无关段落。删除冗余段落时after可为空字符串，不重写整章，不用摘要替代情节，也不增加解释、证人或支线凑字数。"
        if whole_allowed:
            payload["JSON_CONTRACT"]={"patches":[],"replacement":"完整的新章节正文","source_hash":digest(chapter["text"]),"protected_change":False}
            payload["任务"]+=f" 当前实际{actual_chars}字，计划{target_chars}字，需要处理篇幅或视角问题。本次使用replacement返回约{target_chars}字的完整章节，patches保持空数组，不复制大段原章。整章替换以本章任务为范围，不提前写后续章节的专属事件或结局，也不为凑字数重演前章事件。必须写到完整结尾，不得停在未闭合的引号或半句对话。"
        body_complete=True
        repair_role='editor' if whole_allowed or any(i.get('category') in {'视角','因果'} for i in issues) else 'writer'
        if whole_allowed:
            # Keep source text once. Historical prose/beat copies compete with
            # the editor's current requirements and encourage copying defects.
            keep={'作者要求','本次要求','当前章节','修订任务','本次已授权纠正的事实','未改动的相邻章节依据',
                  '作者保留的原文','修订验收','前章结尾','后章开头','叙述要求','本章任务','上轮未应用原因','原稿已有来源依据','程序需核对的视角风险'}
            payload={k:v for k,v in payload.items() if k in keep}
            payload['人物设定']=book['plan'].get('characters',[])
            payload.pop('JSON_CONTRACT',None)
            payload['OUTPUT_CONTRACT']='只返回修改后的本章完整正文，不输出JSON、标题、章号或解释。结束时可在末行输出CHAPTER_END。'
            payload['任务']=f'执行作者本次要求和有效编辑意见，遵守修订验收。只返回第{number}章约{target_chars}字的完整纯正文。保留未获授权改变的人物身份、核心动机、结局和本章必要事件。以本章任务为范围，不提前写后续章节专属事件，也不为凑字数重演前章。原文哈希由程序核验，无需抄写。不得用省略或摘要代替正文，必须写到完整句子与闭合引号后结束。'
            result=self.gateway.call(job['id'],op+':body','repair',payload,role=repair_role)
            replacement=result['text'].strip()
            replacement=re.sub(r'^```(?:text|markdown)?\s*\n|\n```$','',replacement).strip()
            replacement=re.sub(rf'^\s*(?:{number}|第{number}章)\s*\n','',replacement).strip()
            replacement=re.sub(r'(?:<CHAPTER_END>|CHAPTER_END)\s*$','',replacement).strip()
            body_complete=result.get('finish_reason')=='stop' and bool(re.search(r'[。！？.!?][”\"’\']?$',replacement)) and not replacement.startswith(('{','['))
            data=dict(patches=[],replacement=replacement,source_hash=digest(chapter['text']))
        else:
            data = self.gateway.structured(job["id"],op,"repair",payload,role=repair_role)
        data=references.edits(data, chapter['text'], number)
        text = chapter["text"]
        original_spans=[]
        valid = body_complete and not data.get("protected_change",False)
        rejected=[]
        if not body_complete:rejected.append('修改正文未完整结束或返回了错误格式')
        if data.get('protected_change'):rejected.append('修改涉及未经授权的核心设定')
        if data.get("replacement"):
            valid = valid and isinstance(data["replacement"],str) and data.get("source_hash")==digest(chapter["text"]) and whole_allowed
            if not whole_allowed:rejected.append('本次只允许局部修改')
            if data.get('source_hash')!=digest(chapter['text']):rejected.append('修改引用的原文版本不匹配')
            if valid:
                text=data["replacement"].strip()
        for patch in data.get("patches",[]):
            before,after = patch.get("before",""), patch.get("after","")
            if not isinstance(before,str) or not isinstance(after,str):
                rejected.append('修改前后文本格式无效')
                valid=False
                break
            if before == after:
                rejected.append('模型返回了内容相同的修改前后片段，作者要求未落实')
                continue
            if not whole_allowed and actual_chars>=500 and before.strip()==chapter['text'].strip() and after.strip():
                # Reduce a full-text envelope only when a substantial original
                # prefix/suffix is literally unchanged; a real rewrite still fails.
                old=chapter['text'];new=after.strip();left=0
                while left<min(len(old),len(new)) and old[left]==new[left]:left+=1
                right=0
                while right<min(len(old)-left,len(new)-left) and old[-right-1]==new[-right-1]:right+=1
                if left+right<max(100,len(old)*.2):
                    rejected.append('模型把整章替换伪装成局部补丁，本次修改范围不允许')
                    valid=False
                    break
                span=(left,len(old)-right)
                if any(span[0]<b and a<span[1] for a,b,_ in original_spans):
                    rejected.append('多个补丁覆盖同一段原文，不能确定修改顺序');valid=False;break
                original_spans.append((*span,new[left:len(new)-right if right else len(new)]))
                continue
            if before and text.count(before)!=1 and "\\n" in before:
                decoded=before.replace("\\n","\n")
                if text.count(decoded)==1:
                    before,after=decoded,after.replace("\\n","\n")
            paragraph=patch.get('paragraph')
            paragraph_end=patch.get('paragraph_end',paragraph)
            if paragraph is None and chapter['text'].count(before)!=1:
                refs=[r for r in requests if r['id'] in patch.get('request_ids',[]) and
                      r.get('quote')==before and type(r.get('paragraph')) is int]
                positions={(r['paragraph'],r.get('paragraph_end')) for r in refs}
                if len(positions)==1:paragraph,paragraph_end=next(iter(positions))
            span=locate_patch(chapter['text'],before,paragraph,paragraph_end) if before else None
            if span is None:
                rejected.append('修改位置无法唯一定位：请提供当前段落编号及该段逐字原文')
                valid=False
                break
            if not add_patch_span(original_spans, span, after):
                rejected.append('多个补丁覆盖同一段原文，不能确定修改顺序')
                valid=False
                break
        if original_spans and valid:
            for start,stop,after in sorted(original_spans,reverse=True):
                text=text[:start]+after+text[stop:]
        valid=valid and bool(text.strip())
        for old,new in names.items():text=text.replace(old,new)
        text, quote_edits = normalize_dialogue_quotes(text) if text != chapter['text'] else (text, [])
        if quote_errors(text) > quote_errors(chapter['text']):
            rejected.append('修改正文留下了未闭合的引号')
            valid=False
        if any(i.get('category')=='视角' and i.get('origin')!='author' for i in issues):
            for pattern in (r'我猜|我推测|猜他|猜她|我以为他|我以为她',r'后来.{0,8}告诉我|有人告诉我|邻居告诉我'):
                if len(re.findall(pattern,text))>len(re.findall(pattern,chapter['text'])):
                    valid=False
                    rejected.append('视角修改新增猜测或转述，不能据此掩盖原有越界细节')
        if any(i.get('category') in {'视角','称谓'} and i.get('origin')!='author' for i in issues):
            problems=pov_patch_guard(source_baseline,text,narrator_name(book['brief'],book['plan']),source_baseline)
            if problems:
                valid=False
                rejected.extend(problems)
        if length_issues and text!=chapter['text'] and abs(chars(text)-target_chars)>=abs(actual_chars-target_chars):
            rejected.append('修改没有改善实际篇幅偏差')
            valid=False
        validation=None
        requests_report=[]
        safety=mechanical_report(chapter['text'],text,
            revision['chapters'][number-2]['text'] if number>1 else '',instruction)
        if text!=chapter['text'] and not safety['passed']:
            valid=False
            rejected.extend(r['reason'] for r in safety['failures'])
        semantic_validation=whole_allowed or any(i.get('category') in {'视角','称谓','重复','因果'} or i.get('origin')=='author' for i in issues)
        reference_check=job.get('workflow')=='review_revise_accept' and any(i.get('category') in {'视角','称谓'} for i in issues)
        if valid and text!=chapter['text'] and semantic_validation and (reference_check or max(chars(text),actual_chars)>=100 or any(i.get('origin')=='author' for i in issues)):
            immutable_context=source_context(revision,number,instruction,focused_issues,after=text)
            try:
                validation=self.gateway.structured(job['id'],op+':validate','repair_check',dict(
                    作者要求=book['brief'],本次要求=instruction,本章任务=task,修订任务=references.public,
                    修改前=chapter['text'],修改后=text,有效问题=public_issues,
                    修改后段落=[dict(id=i+1,text=p) for i,p in enumerate([p.strip() for p in text.splitlines() if p.strip()])],
                    前章结尾=payload['前章结尾'],后章开头=payload['后章开头'],
                    未改动的相邻章节依据=immutable_context,
                    作者确认事实=[f for f in revision['facts'] if f.get('chapter')==number and f.get('status')=='author_confirmed' and valid_fact(f,revision['chapters'])],
                    任务='必须同时返回unapproved_change、preservation_evidence、request_checks和fact_checks四个字段，不能漏掉保留证据或布尔结论。preservation_evidence引用修改后仍保留的必要事件；无因果任务时fact_checks返回空数组。逐项验收修订任务，只用给出的r1、r2短编号，每项都返回request_checks，不返回issue_checks。每项核对全部限定条件，某一条件未满足即unresolved；不能只因开头写了我或原句消失就声称任务已完成。检查是否把不可见的私下细节搬进新造报道、转述或证人说法里；只有原稿已有来源支持的信息才可保留。不提出新风格偏好。无法核实则uncertain。证据只填当前修改后段落的整数id，不复制正文，不输出长引文。段落副本不是另一遍事件。reason不超过80字。因果任务填fact_checks，前提选择未改动的正文依据中的本章或相邻章节；只能引用原稿保留的前提，不得用新增句子证明自身。只换措辞、改物品来源、补造地址或暗示时钟不准不能当修复。',
                    JSON_CONTRACT=dict(unapproved_change=False,preservation_evidence=dict(chapter=number,paragraph=1),
                        fact_checks=[dict(request_id=r['id'],premise_evidence=dict(chapter=number,paragraph=1),
                            after_evidence=dict(chapter=number,paragraph=1),status='resolved/unresolved/uncertain',
                            resolution='same_entity_same_state/distinct_entity/remove_conflicting_claim/correct_time/documented_transition',
                            premise_value='前提中的状态或数值',after_value='修后状态或数值',no_new_assumptions=True,no_regression=True,
                            reason='两处为何已兼容，不能只说原句消失') for r in causal_requests(references.public,public_issues)],
                        request_checks=[dict(request_id=r['id'],status='resolved/unresolved/uncertain',preserved=True,no_regression=True,
                            evidence=dict(chapter=number,paragraph=1),reason='本项是否落实且整段与相邻上下文一致') for r in references.public])),role='editor')
                validation=references.validation(validation,text,number,immutable_context)
            except (FormatError, Conflict) as exc:
                current_warning=f'第{number}章修订复核暂不可用：{type(exc).__name__}；修改已通过程序校验，保留为待人工复核。'
                validation={'status':'unavailable','reason':current_warning,'detail':str(exc)}
                issues.append(dict(id=f'{op}:validation',chapter=number,category='复核',status='uncertain',reason=current_warning,origin='system'))
            checks, requests_report=aggregate_checks(requests,validation,text,require_no_regression=reference_check)
            facts=fact_proof(requests,focused_issues,validation,text,immutable_context)
            validation['fact_report']=facts
            for fact in facts:
                if fact['status']!='resolved':
                    for row in requests_report:
                        if row['request_id']==fact['request_id']:row.update(status=fact['status'],reason=fact['reason'])
                    for row in checks:
                        if row['issue_id']==fact['issue_id']:row.update(status=fact['status'],reason=fact['reason'])
            if any(f['status']=='unresolved' for f in facts):
                valid=False
                rejected.append('修改后的事实仍与未改动前章冲突')
            validation['effective_issue_checks']=checks
            validation['request_report']=requests_report
            checks=checks if isinstance(checks,list) else []
            proof=validation.get('preservation_quote')
            proven=validation.get('unapproved_change') is False and isinstance(proof,str) and bool(proof) and proof in text
            for issue in issues:
                matching=[c for c in checks if isinstance(c,dict) and c.get('issue_id')==issue['id']]
                allowed_statuses={'resolved','unresolved','uncertain'} if issue.get('origin')=='author' else {'resolved','unresolved'}
                proven=proven and len(matching)==1 and matching[0].get('preserved') is True and matching[0].get('status') in allowed_statuses and isinstance(matching[0].get('quote'),str) and bool(matching[0]['quote']) and matching[0]['quote'] in text
            if validation.get('status')=='unavailable':
                proven=True
            if not proven:
                length_only=bool(length_issues) and not any(i.get('category') not in {'篇幅'} for i in issues)
                if length_only and text!=chapter['text'] and abs(chars(text)-target_chars)<abs(actual_chars-target_chars):
                    # A length-only patch already passed deterministic anchor,
                    # version and improvement checks.  A malformed semantic
                    # verification must not discard a valid compression; keep
                    # the result with an explicit manual-review marker.
                    validation={'status':'unavailable','reason':'篇幅补丁已通过程序校验，但语义复核没有返回完整证据。'}
                    proven=True
                else:
                    valid=False
                    rejected.append('修订未取得完整的保留情节与原问题核验依据')
        def commit(db,current,target):
            if current['revision']!=revision['id'] or (target['candidate'] or target['accepted'])!=revision['id']:
                raise Conflict('修订依据已变化，保留响应但不覆盖当前版本')
            applied=valid and text!=chapter['text']
            current.setdefault('repair_safety_checks',[]).append(dict(chapter=number,
                before_hash=digest(chapter['text']),after_hash=digest(text),report=safety))
            if not any(i.get('origin')=='author' for i in issues) and any(
                    chapter['text'].count(i['quote'])!=text.count(i['quote'])
                    for i in target.get('retained_issues',[]) if i.get('quote')):
                applied=False
                rejected.append('修改触及作者已选择保留的原文')
            current["verification_targets"] = repair_targets(current.get("verification_targets", []), issues, number, revision)
            if validation is not None:
                current.setdefault('repair_validations',[]).append(dict(revision=revision['id'],chapter=number,
                    after_hash=digest(text),report=validation,applied=applied))
                if validation.get('status')=='unavailable':
                    current.setdefault('warnings',[]).append(validation.get('reason','修订复核暂不可用；保留为待人工复核。'))
            current["repair_queue"] = queue[1:]
            if quote_edits:
                self.store.event(db, job['id'], 'dialogue_quotes_normalized', chapter=number, edits=quote_edits)
            if applied:
                # A saved edit is not proof that the author's request was fulfilled.
                checks = (validation or {}).get('effective_issue_checks', (validation or {}).get('issue_checks', []))
                author_proven = all(len(matches := [c for c in checks if c.get('issue_id')==i['id']]) == 1 and
                    matches[0].get('status')=='resolved' and matches[0].get('preserved') is True and
                    isinstance(matches[0].get('quote'),str) and bool(matches[0]['quote']) and matches[0]['quote'] in text
                    for i in issues if i.get('origin')=='author')
                author_ids={i['id'] for i in issues if i.get('origin')=='author'}
                author_proven = author_proven and (not author_ids or bool(requests_report)) and all(r['status']=='resolved' for r in requests_report if r['issue_id'] in author_ids)
                current["unapplied_author_requests"]=[i for i in current.get("unapplied_author_requests",[]) if i.get("chapter")!=number]
                current['pending_author_requests'] = [i for i in current.get('pending_author_requests', []) if i.get('chapter')!=number]
                if author_proven:
                    current['pending_repair_checks'] = [r for r in current.get('pending_repair_checks', []) if r['chapter']!=number]
                else:
                    for issue in [i for i in issues if i.get('origin')=='author']:
                        matching = [c for c in checks if c.get('issue_id')==issue['id']]
                        current['pending_author_requests'].append(dict(issue,
                            check_status='unresolved' if len(matching)==1 and matching[0].get('status')=='unresolved' else 'uncertain'))
                    current.setdefault('pending_repair_checks', []).append(dict(chapter=number,reason='修改已保存，但作者要求未取得逐项验收通过依据'))
                current.setdefault('failed_repairs', {}).pop(str(number), None)
                if validation and validation.get('status')=='unavailable':
                    current.setdefault('pending_repair_checks', []).append(dict(chapter=number,reason='语义验收暂不可用，已保存候选供复核'))
                chapters = list(revision["chapters"])
                chapters[number-1] = {**chapter,"text":text}
                facts = [f for f in revision["facts"] if f.get("chapter") != number]
                rev = self.store.revision(db,target,chapters,facts,job["id"],revision["complete"])
                change(current,revision=rev["id"],stage="extract",extract_chapter=number,after_extract="repair")
                current['repair_partial']=None
            else:
                reason='；'.join(dict.fromkeys(rejected)) or '没有提出可应用的正文变更'
                unresolved = [r for r in data.get('unresolved_requests',[]) if isinstance(r,dict) and
                    any(t['id']==r.get('request_id') for t in requests) and isinstance(r.get('reason'),str)]
                if unresolved:
                    reason += '；未处理的任务：'+'；'.join(r['reason'] for r in unresolved)
                current['repair_partial']=dict(chapter=number,text=text if text!=chapter['text'] else data.get('replacement',''),complete=False,reason=reason)
                self.store.event(db,job["id"],"repair_unapplied",chapter=number,reason=reason)
                current.setdefault("warnings",[]).append(f"第{number}章修改未应用：{reason}。已保留修改前的内容与响应。")
                current.setdefault('failed_repairs', {})[str(number)] = dict(chapter=number,reason=reason,issues=issues)
                for issue in issues:
                    if issue.get("origin")=="author":
                        pending=current.setdefault("unapplied_author_requests",[])
                        if not any(i["id"]==issue["id"] for i in pending):
                            pending.append({**issue,"status":"pending","reason":"作者要求尚未应用："+issue.get("reason","")})
            record_progress(current,target,chapter['text'],text,issues,applied,validation,op)
            actual = dict(revision,chapters=[dict(c,text=text) if c['number']==number and applied else c
                for c in revision['chapters']])
            if all(stalled(current,target,actual,i) for i in issues):
                current.setdefault('failed_repairs', {})[str(number)] = dict(chapter=number,issues=issues,
                    stalled=True,reason='同一问题连续两次未取得有效修订进展，已停止自动重试；请核对候选或提出新的定向要求')
                current['notice'] = f'第{number}章修订停滞，候选及未解决问题已保留。'
                self.store.event(db,job['id'],'repair_stalled',chapter=number,issues=[i['id'] for i in issues])
            return {"applied":applied}
        self.store.node_commit(job["id"],op,commit)
        return state


    def finish(self,state):
        job,book,revision=self.load(state)
        if job['kind']=='review':
            report=book.get('quality_report') or {}
            if report.get('revision')!=revision['id']:
                raise Conflict('当前版本尚未完成整稿审查')
            def reviewed(db,current,target):
                issues=[i for i in current.get('issues',[]) if i.get('status') not in {'invalid','retained','resolved'}]
                current['revision_result']=revision_outcome(current)
                outcome='issues_found' if issues else 'review_pending' if current['revision_result']['state']!='ready' else 'no_issue_reported'
                current['audit_result']=dict(state=outcome,issues=len(issues),revision=revision['id'])
                change(current,status='completed',error=None,notice='整稿审查已完成，正文未改写；审查意见及未核验项保留，不能将任务完成当作终稿通过。')
                return {'reviewed':revision['id'],'issues':len(issues)}
            self.store.node_commit(job['id'],f"{job['id']}:review-finish:{revision['id']}",reviewed)
            return state
        if job["kind"]=="refresh_memory":
            def refreshed(db,current,target):
                change(current,status="completed",error=None,
                    notice="故事状态已整理，正文保持原样；模型提取的关系与状态仍待作者核对。")
                return {"memory_refreshed":True,"revision":revision["id"]}
            self.store.node_commit(job["id"],f"{job['id']}:memory-finish:{revision['id']}",refreshed)
            return state
        if not revision["chapters"] or any(not c.get("complete") or not c["text"].strip() for c in revision["chapters"]):
            raise Conflict("正文尚未完整，不能交付完整候选")
        full=len(revision["chapters"])==book["brief"]["chapter_count"]
        if not full and job["kind"] not in {"revise","compliance"}:
            raise Conflict("正文章节数与计划不一致")
        length=length_report(revision,book,job.get('chapter_scope'))
        has_length_contract=(type(book['brief'].get('max_total_chars')) is int or
                             chapter_limits(book['brief'])!=(None,None))
        length_pending = has_length_contract and (length.get('status') in {'over','under'} or bool(length.get('chapters')))
        if length_pending and not job.get('local_review_scope'):
            reason = '当前修订范围或单章限制无法满足全文目标，请调整范围、篇幅或章节计划' if not length['scope_feasible'] else '有限修订后篇幅仍未达标，请调整篇幅或创建定向修订任务；可暂停后导出候选供人工处理'
            raise Conflict('当前候选仍有篇幅问题，不能标记为完整候选；'+reason)
        report=book.get('quality_report') or {}
        if job["kind"] in {"write","continue","revise"} and report.get('revision')!=revision.get('id'):
            raise Conflict('当前正文版本尚未完成对应的全文审稿，不能交付完整候选')
        def commit(db,current,target):
            rev=self.store.revision(db,target,revision["chapters"],revision["facts"],job["id"],full and not length_pending)
            # Finalization changes identity, not the reviewed text or evidence.
            for owner in (current, target):
                reviewed=owner.get('quality_report')
                if reviewed and reviewed.get('revision')==revision['id'] and reviewed.get('content_hash')==revision['hash']:
                    owner['quality_report']={**reviewed,'source_revision':revision['id'],'revision':rev['id'],
                        'content_hash':rev['hash'],
                        'coverage':[{**r,'revision':rev['id']} for r in reviewed.get('coverage',[])],
                        'verifications':[{**r,'revision':rev['id']} for r in reviewed.get('verifications',[])]}
            audit=target.get('editorial_acceptance')
            if audit and audit.get('revision')==revision['id']:
                from ..editorial import acceptance_binding
                old_binding=acceptance_binding({**target,'quality_report':report},revision)
                if all(audit.get(k)==v for k,v in old_binding.items()):
                    target['editorial_acceptance']={**audit,**acceptance_binding(target,rev),
                        'source_revision':revision['id']}
            if job.get('local_review_scope'):
                current['length_pending']=length if length_pending else None
                current['quality_report']=dict(current.get('quality_report') or {},length=length)
                target['quality_report']=current['quality_report']
            # Content is unchanged; issue provenance remains tied to its reviewed source.
            current['revision_result'] = revision_outcome(current)
            if current.get('workflow')=='review_revise_accept':
                from ..workflow_review import result
                current['workflow_result']=result(target,rev,current,
                    self.store.get('revisions',current['workflow_input_revision'],db))
                current['workflow_phase']='finished'
            status = 'revision_incomplete' if full and current['revision_result']['state']=='incomplete' else 'candidate_ready' if full else 'completed'
            change(current,revision=rev["id"],status=status,error=None)
            if current.get('workflow')=='review_revise_accept':
                outcome=current['workflow_result']
                current['notice']=f"系统审改流程结束：来源覆盖{outcome['coverage_passed']}/{outcome['chapters']}章；实际应用修改{len(outcome['repairs_applied'])}章；整稿验收状态{outcome['acceptance']}。"
            if full and current['revision_result']['state']!='ready':
                chapters=[n for n in current['revision_result']['chapters'] if n>0]
                scope=('标题导语' if 0 in current['revision_result']['chapters'] else '')
                scope+=('及' if scope and chapters else '')+('第'+'、'.join(map(str,chapters))+'章' if chapters else '')
                current['notice'] = ('修订未完成' if status=='revision_incomplete' else '候选待复核') + '：'+scope+'仍有未解决或未核验的要求。'
                if length_pending:
                    current['notice']='局部修改候选已保存；全文'+str(length['actual_chars'])+'字，仍未满足当前篇幅要求，另有未核验任务。'
            if not full:
                current["notice"]="已有章节修订完成，整篇仍有待写章节，可创建续写任务。"
            return {"revision":rev["id"]}
        self.store.node_commit(job["id"],f"{job['id']}:finish:{revision['id']}:{digest(book['brief'])}",commit)
        return state

