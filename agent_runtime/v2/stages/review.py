from __future__ import annotations
import re
from copy import deepcopy
from collections import Counter
from time import perf_counter
from ..primitives import Conflict, digest
from ..lifecycle import change
from ..quality import repeated_passages, coverage_report, verification_report, anchored_quote, impact_report, automatic_issue,canonical_review,evidence_span,grounded_pov,source_candidates,source_choices,normalize_issue,pov_regressions
from ..repetition import deliberate_repeat
from ..departure import departure_issues
from ..control import length_report, event_replays, pov_leads, source_cues, conflicting_event_evidence
from ..runtime_helpers import paragraphs
from ..repair_policy import failed_chapters, begin_supplement
from .. import workflow_review
from ..efficiency import cached_chapter_checks, remember_chapter_checks, repairable_chapters
from ..review_stopping import stop_before_review, remember_review, begin_round, expression_advisories, review_basis
from ..review_stopping import finish_round_verification, no_round_progress, commit_stop
from ..edit_impact import plan_valid


def verification_context(targets, instruction):
    """Send issue evidence, not persistence metadata or repeated global requests."""
    fields = {"id", "chapter", "paragraph", "quote", "category", "reason", "suggestion",
              "protected", "defect_type", "scope", "related_evidence", "repair_target_chars",
              "length_tolerance", "target"}
    result = []
    for target in targets:
        row = {k:v for k,v in target.items() if k in fields}
        for key in ("reason", "suggestion"):
            if instruction and row.get(key) == instruction:
                row[key] = "按本次要求核对此章，完整作者要求见本次要求字段。"
        if row.get("suggestion") == row.get("reason"):
            row.pop("suggestion", None)
        result.append(row)
    return result


def current_verification_context(targets, instruction):
    # Historical quotations are not current manuscript occurrences.
    return [{k:v for k,v in row.items() if k not in {'quote','related_evidence'}}
            for row in verification_context(targets,instruction)]


def chapter_check_examples(revision, numbers):
    refs={r['chapter']:r for r in source_candidates(revision)}
    return [dict(chapter=n,pov='pass/issue/uncertain',quote_paragraph=1,quote='本章当前原文',
        reason='核对所有段落后说明来源',segments=[dict(start=1,end=refs[n]['paragraph_count'],
            source='direct/reported/remembered/inferred/missing',quote_paragraph=1,
            source_paragraph=(refs[n]['candidates']['direct'] or refs[n]['candidates']['reported'] or [1])[0])])
        for n in numbers]


def source_quote_examples(revision, numbers):
    """Quote references avoid copying an invalid numeric default into a retry."""
    rows = chapter_check_examples(revision, numbers)
    for row in rows:
        chapter = next(c for c in revision['chapters'] if c['number'] == row['chapter'])
        segment = row['segments'][0]
        number = segment.pop('source_paragraph')
        segment['source_quote'] = paragraphs(chapter['text'])[number - 1]
    return rows


def _committee_source_contract(revision, numbers):
    options = [dict(key=key, chapter=row["chapter"], source=row["source"], paragraph=row["paragraph"])
               for key, row in source_choices(revision).items() if row["chapter"] in numbers]
    examples = chapter_check_examples(revision, sorted(numbers))
    for row in examples:
        segment = row["segments"][0]
        segment.pop("source_paragraph")
        choice = next((item for item in options if item["chapter"] == row["chapter"]), None)
        if choice is None:
            row["pov"] = "uncertain"
            segment["source"] = "missing"
        else:
            segment.update(source=choice["source"], source_key=choice["key"])
    return options, examples


class ReviewStage:
    def coverage_retry_call(self, job, op, payload):
        from ..gateway import FormatError
        from ..primitives import Conflict
        try:
            return self.gateway.structured(job['id'], op, 'pov_review', payload, role='editor')
        except (FormatError, Conflict) as exc:
            if self.store.get('jobs', job['id']).get('control'):
                raise
            with self.store.tx() as db:
                self.store.event(db, job['id'], 'coverage_retry_unavailable', reason=str(exc),
                    notice='已有审稿证据保留，来源未通过的章节仍待核验')
            return None

    def acceptance_call(self,job,op,payload):
        from ..gateway import FormatError
        from ..primitives import Conflict
        try:
            return self.gateway.structured(job['id'],op,'manuscript_audit',payload,role='editor')
        except (FormatError,Conflict) as exc:
            if self.store.get('jobs',job['id']).get('control'):
                raise
            with self.store.tx() as db:
                self.store.event(db,job['id'],'manuscript_audit_unavailable',reason=str(exc),
                    notice='修订与审稿记录保留，整稿验收仍待完成')
            return None

    def review(self, state):
        job, book, revision = self.load(state)
        reused_pov = []
        if job.get('continuation_pending'):
            from ..workflow_resume import resume_review
            return resume_review(self, state, job, book, revision)
        if job.get('supplement_scope') or job.get('local_review_scope'):
            return self.review_supplement(state, job, book, revision)
        # A brief/replan can change the acceptance contract without changing
        # the manuscript revision. Bind the operation to both brief and plan
        # hashes so an old review result cannot short-circuit the new policy.
        op = f"{job['id']}:review:{job['round']}:{revision['id']}:{digest(book['brief'])}:{digest(book['plan'])}"
        use_committee = job.get("review_mode", "single") == "committee" and job["kind"] != "compliance"
        if use_committee:
            op += ":committee:" + review_basis(job, book, revision)
        if job.get('post_supplement_review'):
            op += ':post-supplement'
        if self.store.operation(op):
            return state
        if stop_before_review(self, job, book, revision):
            return state
        anchored = [{"chapter":c["number"],"paragraphs":[{"id":i+1,"text":p} for i,p in enumerate(paragraphs(c["text"]))]}
                    for c in revision["chapters"]]
        payload = self.context(job,book,revision)
        edit_scope=job.get('author_edit_plan') or {}
        if plan_valid(edit_scope,book,revision):
            payload['人工编辑影响范围']={k:edit_scope.get(k,[]) for k in
                ('changed_chapters','model_refresh_chapters','local_index_chapters','review_chapters','boundary_chapters')}
        payload.update(稿件版本=revision["id"], 稿件标题=revision.get("title",book["title"]),
            稿件导语=revision.get("lead",book["plan"].get("lead","")),正文=anchored,
            任务="审查此版本全文。最多报告8个最值得处理的问题，优先情节重复、视角跳跃、因果矛盾。只报告有原文依据的实际问题，单纯偏好另一种比喻或句式不算明确缺陷。重返地点不等于重复剧情，角色说法不等于事实；不要为了解释而加证物或支线。涉及身份、动机、结局变更必须标记protected。无法确定的标记uncertain。",
            JSON_CONTRACT={"issues":[{"target":"body/title/lead","chapter":1,"paragraph":1,"quote":"逐字原文", "category":"重复/视角/因果/篇幅/语言",
                "reason":"实际问题", "suggestion":"最小修订建议", "certainty":"clear/uncertain", "protected":False}]})
        payload['任务'] += ' 正文中的章、段编号是唯一发生位置；其他字段的索引或引文副本不算第二次事件。同一位置不能与自身比较为重复。确认缺席、结果概括与角色说法不是事件重演。未交代取物、转信、到场的每一步不等于事实不可能发生。'
        task = "compliance" if job["kind"] == "compliance" else "review"
        similarity = repeated_passages(revision, job['instruction'], exact_only=use_committee) if task == "review" else []
        if task=='review' and not use_committee:similarity+=event_replays(revision)
        source_leads=pov_leads(revision,book) if task=='review' else []
        length=length_report(revision,book,job.get('chapter_scope')) if task=='review' else None
        verification_targets = job.get("verification_targets", []) if task == "review" else []
        verification_aliases={t['id']:(f'v{n+1}' if workflow_review.enabled(job) else t['id'])
            for n,t in enumerate(verification_targets)}
        if task == "review":
            payload['整稿必查项目']=[
                '完整标题中每个时间或身份限定词，必须与实际发生的事件对应，不能省略限定词后声称兑现。',
                '逐章核对明确的时间标记及其转换；区分当前、回忆和未来，不能把几天和几年混为一段。',
                '录用、面试、入职、创业与公司所有权是不同状态，核对已发生结果是否被重复或撤回。',
                '第一人称的他人独处场景和私人记忆必须有正文已有来源，不能靠大纲或假想转述。',
                '经营失败不等于建筑物倒塌，会议表态不等于所有合同和股权立即完成法律变更。',
                '已离开地点后的后章是否倒退到同一时刻；重复求复合场景是否实际新增后果。',
                '结局保持叙述者当下可知的范围，不能仅加听说就断言他人终身状态。']
            payload['任务'] += ' 先核对上述事实，再审语言。同类句式和总结重复合并为一项语言建议，不得占满问题列表而漏掉事实、视角和连续性问题。'
            payload.update(重复线索=similarity,
                待验证的原问题=[dict(row,id=verification_aliases[row['id']]) for row in
                    current_verification_context(verification_targets, job.get("instruction", ""))],
                实际篇幅与分配=length)
            payload['来源段落候选']=source_candidates(revision)
            payload['任务']+=' 来源段落候选只给出字面提示，不是全章通过证明。每个segment仍需核对其中所有段落，source_paragraph须选实际包含该来源的编号，不能把示例1当默认值。章末范围以paragraph_count为准。待验证原问题描述属于历史要求，不能把其中说法当当前正文。'
            payload["任务"] += (
                " 必须逐章核对视角并返回chapter_checks，不能只检查前几章。pass只表示本次模型未发现问题，"
                "每章附一句该章逐字原文及判断依据，并用segments完整覆盖本章所有段落，段落范围不得重叠；来源无法核对时返回missing，不得用单句引文代替全章覆盖。出现他/她、人物对话、明确回忆或转述本身不是视角错误。"
                " 对重复线索比较两处的事件及后果，有意引用或新增信息不应删除。"
                " 八项上限仅针对其他新增建议；视角问题及待验证原问题不得因上限遗漏。"
                " 每个待验证原问题返回verifications：核对问题是否消失、必要事件身份结局是否保留、"
                "与前后文是否产生新矛盾。引用修改后的当前章节原文。无法确定返回uncertain，"
                "不能仅因原句消失就认定已修复。仍存在的有效问题同时加入issues以便有限修订。")
            payload['任务'] += " 对后文影响中每章返回dependency_checks，核对被修改前章与本章承接、知情范围、状态是否矛盾。判断重复剧情应对比事件及结果，不只比较措辞。不要因为scene_id未提取就认定场景没有发生，回到正文核对。"
            payload['任务'] += (" 可以返回零个问题，不要凑足八个。只有叙述者不可能知道的信息才是pov_leak；"
                "每条理由最多120字，引文只取必要的连续片段且不超过160字。输出结论，不写反复推演。无问题的说明放核对表，不放issues。"
                "同一事件无新后果重新演出才是replayed_event，并给出另一处related_evidence；"
                "contradiction必须有两处互不相容的事实原文，不得把缺少交代、时间过渡、铺垫或情感描写算作因果矛盾。"
                "例如店主再次进入自己的店完全正常；人物说要回家取存折，次日拿存折出现，无需另写取存折过程；"
                "维修人员到场无需预先写预约过程；回忆旧台词、后来听到别人转述也不等于重复或视角越界。"
                "其他节奏、语言、详略意见只能标preference或uncertain，不要求自动修稿。")
            payload['任务'] += (
                " 输出紧凑JSON，不缩进、不输出Markdown。只返回JSON_CONTRACT中的字段，"
                "不要抄回输入的问题记录、历史状态、哈希、修改前全文或作者要求。"
                "核对表每条理由不超过60字，引文优先取不超过60字的唯一连续片段；"
                "需要更长引文才能唯一定位时可到160字。"
                "chapter_checks的segments按同一场景和信息来源合并连续段落，"
                "不要把同一亲历场景逐段拆成大量相同说明；不同来源须分别核对，仍须完整覆盖。"
                "所有原问题的verifications必须返回，不能为了缩短输出漏掉核对项。")
            payload['任务'] += (' 整稿还须核对事件推进、状态连续、证据能证明的范围、现实医疗与财产结果、标题承诺与结局、语言。'
                '区分欠缺前提与两处事实矛盾；第一人称在场听到判决并非预知，住院与后来出院之间有明确时间过渡不矛盾。'
                '上周的对话不能替代当天动作，争吵不等于确诊，持卡人挂失自己的卡不等于法院冻结夫妻财产。'
                '同一场景的延续问答、明确回忆不等于事件重演。不要以补造诊断、证人、犯罪或强制程序来圆标题。')
            payload['任务'] += ' segments用quote_paragraph、source_paragraph填写当前正文段落id，程序直接取该段原文验证。不要在segments复制正文，整个同源场景合为一个起止范围。chapter_checks.quote只取一句不超过60字的原文。'
            payload['JSON_CONTRACT']['issues'][0].update(quote_paragraph=1,defect_type='pov_leak/replayed_event/contradiction/preference/uncertain',
                scope='paragraph/chapter（仅整章持续使用错误视角时选chapter）',
                related_evidence=[dict(chapter=1,paragraph=1,quote='另一处互相冲突或重复的原文；视角问题可留空数组')])
            payload["JSON_CONTRACT"].update(
                dependency_checks=[dict(chapter=1,status='pass/issue/uncertain',quote_paragraph=1,reason='与前章变化的核对结果')],
                chapter_checks=(source_quote_examples if workflow_review.enabled(job) else chapter_check_examples)(revision,[c['number'] for c in revision['chapters']]),
                verifications=[dict(issue_id=verification_aliases[t['id']],status="resolved/dismissed/unresolved/uncertain",
                    chapter=t['chapter'],**(dict(field=t['target']) if t.get('chapter')==0 and t.get('target') in {'title','lead'} else dict(quote_paragraph=1)),preserved=True,no_regression=True,
                    reason="针对原问题的当前依据") for t in verification_targets])
            payload['任务']+=' 原问题核验只用给出的v1、v2短编号，逐项返回对应当前章节的quote_paragraph整数，不复制旧稿引文。已证实的模型误报可用dismissed并给出当前反证；不为撤回误报而强行改正文。作者要求不能自动撤回。'
        if task=="compliance":
            payload["任务"]="只做投稿风险检查，依据提供的本机规则和政策资料，最多报告8项。逐项引用稿件原文，说明对应的本地条款与风险。不评判文学优劣，不修改正文，不保证过审；本机资料不等于当前平台公告。标题与导语问题分别用target=title/lead，chapter=0。"
            payload["JSON_CONTRACT"]["issues"][0]["category"]="合规/原创/格式/投稿"
        header_issues=[]
        if task=='review' and workflow_review.enabled(job) and job['round']==0 and re.search(
                r'当天|次日|(?:\d+|[一二三四五六七八九十两]+)(?:天|年|月|小时|分钟)(?:后|前)',
                revision.get('title','')+revision.get('lead','')):
            header=self.gateway.structured(job['id'],op+':header-facts','review',dict(
                作者要求=book['brief'],本次要求=job['instruction'],稿件标题=revision.get('title'),稿件导语=revision.get('lead'),
                正文=anchored,审查范围='title_lead',
                任务='只核对标题和导语的明确时间、身份、事件结果承诺是否与正文已发生事实一致。不审查其他正文问题，不评价标题吸引力、语言偏好或缺少逐步交代。不改稿。实际冲突须引用对应字段逐字原文及正文另一处互不相容的事实。无冲突返回issues:[]。',
                JSON_CONTRACT=dict(issues=[dict(target='title/lead',chapter=0,paragraph=0,quote='对应字段实际原文',
                    category='因果',defect_type='contradiction',reason='两处明确事实如何不相容',suggestion='仅纠正对应字段事实',
                    certainty='clear/uncertain',protected=False,related_evidence=[dict(chapter=1,paragraph=1,quote='正文已有事实原文')])])),role='editor')
            header_issues=[i for i in header.get('issues',[]) if i.get('target') in {'title','lead'}]
        committee = None
        if use_committee:
            from ..review_committee import run_review_committee
            fan_in_op = op + ":fan-in"
            saved = self.store.operation(fan_in_op)
            if saved is None:
                result = run_review_committee(self.gateway, job, book, revision, op, anchored, story_context=payload)
                metadata = result["committee"]
                if not metadata["complete"]:
                    with self.store.tx() as db:
                        self.store.event(db, job["id"], "review_committee", **metadata)
                    errors = [f"{role}: {stats['error']}" for role, stats in metadata["roles"].items()
                              if stats["error"]]
                    raise Conflict("审稿委员会未完成，已保留调用账本：" + "；".join(errors))

                def record_fan_in(db, current, target):
                    if current["revision"] != revision["id"] or (target["candidate"] or target["accepted"]) != revision["id"]:
                        raise Conflict("审稿期间候选已变化")
                    self.store.event(db, current["id"], "review_committee", **metadata)
                    return {"review": result}

                saved = self.store.node_commit(job["id"], fan_in_op, record_fan_in)
            if "review" not in saved:
                return state
            data = deepcopy(saved["review"])
            committee = data.pop("committee")
            if verification_targets or revision.get("impacts"):
                # The committee reports new issues. Existing author-target and
                # dependency checks still require their own current evidence.
                checks = self.gateway.structured(job["id"], op + ":evidence-followup", "review", dict(
                    payload, 任务="只核对指定的作者验收目标和前后章依赖。不得提出新的审稿问题。",
                    JSON_CONTRACT={k: payload["JSON_CONTRACT"][k]
                                   for k in ("verifications", "dependency_checks")} | {"issues": []},
                ))
                for key in ("verifications", "dependency_checks"):
                    data[key] = checks.get(key, [])
        else:
            data = self.gateway.structured(job["id"],op,task,payload)
        if header_issues:data['issues']=list(data.get('issues',[]))+header_issues
        reverse_aliases={v:k for k,v in verification_aliases.items()}
        if isinstance(data.get('verifications'),list):
            data['verifications']=[dict(r,issue_id=reverse_aliases.get(r.get('issue_id'),r.get('issue_id')))
                for r in data['verifications'] if isinstance(r,dict)]
        data=canonical_review(revision,data)
        if task=='review' and workflow_review.enabled(job) and job.get('workflow_continuations'):
            data.setdefault('issues',[]).extend(workflow_review.metadata_findings(self,job,book,revision,op))
        if task=='review':
            pov_started = perf_counter() if use_committee else None
            primary_batches = source_rechecks = 0
            perspective_issues=[];perspective_checks=[];dismissed=set()
            pov_chapters={i['chapter'] for i in source_leads if type(i.get('chapter')) is int}
            pov_chapters.update(t['chapter'] for t in verification_targets if t.get('category') in {'视角','称谓'})
            pov_chapters.update(i['chapter'] for i in revision.get('impacts',[]) if type(i.get('chapter')) is int)
            for raw_issue in data.get('issues',[]) if isinstance(data.get('issues'),list) else []:
                if isinstance(raw_issue,dict) and (str(raw_issue.get('category','')).startswith(('视角','称谓')) or raw_issue.get('defect_type') in {'pov_leak','identity_name'}):
                    if type(raw_issue.get('chapter')) is int:pov_chapters.add(raw_issue['chapter'])
            baseline = coverage_report(revision, data, [], require_segments=True,
                first_person=book['brief'].get('pov', '第一人称') in {'第一人称', 'first_person'})
            covered = {r['chapter'] for r in baseline if r['pov'] == 'pass'}
            # A valid complete main review already covers unchanged and affected chapters.
            # Keep explicit POV issues and deterministic leads; fallback only for missing coverage.
            explicit = {i['chapter'] for i in data.get('issues', []) if isinstance(i, dict)
                and i.get('defect_type') in {'pov_leak', 'identity_name'} and type(i.get('chapter')) is int}
            lead_chapters = {i['chapter'] for i in source_leads}
            excluded = covered | explicit | lead_chapters | pov_chapters
            reused_pov = cached_chapter_checks(job, book, revision, excluded)
            if reused_pov:
                numbers = {r['chapter'] for r in reused_pov}
                data['chapter_checks'] = reused_pov + [r for r in data.get('chapter_checks', [])
                    if isinstance(r, dict) and r.get('chapter') not in numbers]
                baseline = coverage_report(revision, data, [], require_segments=True,
                    first_person=book['brief'].get('pov', '第一人称') in {'第一人称','first_person'})
                covered = {r['chapter'] for r in baseline if r['pov'] == 'pass'}
            missing={c['chapter'] for c in anchored}-covered
            pov_chapters = missing | explicit | lead_chapters
            needed = [c for c in anchored if c['chapter'] in pov_chapters]
            for offset in range(0, len(needed), 3):
                batch = needed[offset:offset + 3]
                numbers = {c['chapter'] for c in batch}
                label = '-'.join(str(c['chapter']) for c in batch)
                anchor_instruction = 'quote_paragraph与source_paragraph只写当前正文段落id，不抄段落全文。'
                if use_committee:
                    anchor_instruction = ('quote_paragraph 填 segment 范围内的当前正文段号。'
                                          '来源用本章来源选项中的 source_key，类别须与 source 一致，不填 source_paragraph。'
                                          '来源键仅是候选线索，仍须核验整个范围是否可知。'
                                          '没有可靠来源时用 missing 并返回 issue 或 uncertain。')
                pov_payload = dict(
                    作者要求=book['brief'], 本次作者要求=job['instruction'],
                    人物设定=book['plan'].get('characters', []), 叙述者=book['plan'].get('narrator_name'),
                    稿件版本=revision['id'], 正文=batch,
                    来源段落候选=[r for r in source_candidates(revision) if r['chapter'] in numbers],
                    上次来源核对表=[r for r in data.get('chapter_checks',[]) if r.get('chapter') in numbers],
                    程序未通过原因=[r for r in baseline if r['chapter'] in numbers and r.get('diagnostics')],
                    前章承接=[dict(chapter=n, text=revision['chapters'][n-2]['text'][-700:] if n>1 else '') for n in sorted(numbers)],
                    需核对的来源线索=[i for i in source_leads if i['chapter'] in numbers],
                    任务=('只核对给出的各章视角与称谓，不改写。必须逐章返回完整segments，' + anchor_instruction +
                        '第一人称描写同一亲历场景的他人动作、说话、当庭听到判决，以及明确回忆，都不是越界；不能仅因章首没有我就判错。只有正文明确不在场或不可知的内心才报告问题，不替作者补造来源。给出当前章节逐字引文，理由不超过80字。'),
                    JSON_CONTRACT=dict(issues=[dict(chapter=batch[0]['chapter'], paragraph=1, quote_paragraph=1, quote='错误场景逐字原文',
                        category='视角/称谓', defect_type='pov_leak/identity_name', reason='明确不可知的依据',
                        suggestion='最小修正任务', certainty='clear/uncertain', protected=False, scope='paragraph',
                        related_evidence=[dict(chapter=batch[0]['chapter'], paragraph=1, quote='不在场证据原文')])],
                        chapter_checks=(source_quote_examples if workflow_review.enabled(job) else chapter_check_examples)(revision,[c['chapter'] for c in batch]),
                        lead_decisions=[dict(lead_id='来源线索id', status='issue/dismissed/uncertain', quote='本章来源原文', reason='依据')]))
                if use_committee:
                    options, examples = _committee_source_contract(revision, numbers)
                    pov_payload.pop("来源段落候选")
                    pov_payload["来源选项"] = options
                    pov_payload["JSON_CONTRACT"]["chapter_checks"] = examples
                primary_batches += 1
                pov = self.gateway.structured(job['id'], op + ':perspective-batch:' + label,
                                              'pov_review', pov_payload, role='editor')
                pov=canonical_review(revision,pov)
                checked = coverage_report(revision, pov, [], require_segments=True,
                    first_person=book['brief'].get('pov', '第一人称') in {'第一人称', 'first_person'})
                invalid_sources = {r['chapter'] for r in checked if r['chapter'] in numbers
                    and any(d.get('kind') == 'source_reference' for d in r.get('diagnostics', []))}
                if invalid_sources:
                    # One bounded model recheck of invalid references. Never invent a
                    # source number or rewrite prose to satisfy a formatting check.
                    source_rechecks += 1
                    retry_batch = [c for c in batch if c['chapter'] in invalid_sources]
                    retry = self.coverage_retry_call(job, op + ':coverage-retry:' + label, dict(
                        作者要求=book['brief'], 稿件版本=revision['id'], 正文=retry_batch,
                        程序未通过原因=[r for r in checked if r['chapter'] in invalid_sources],
                        当前来源原文=[dict(chapter=c['chapter'], sources={kind:[dict(paragraph=p,
                            text=c['paragraphs'][p-1]['text']) for p in refs['candidates'][kind]]
                            for kind in refs['candidates']}) for c in retry_batch
                            for refs in source_candidates(revision) if refs['chapter']==c['chapter']],
                        任务='必须同时返回issues和chapter_checks两个数组，没有实际问题须显式返回issues:[]，不能省略。上次来源编号无效，本次每个segment用source_quote逐字引用当前原文中的来源句，不再填写source_paragraph。程序只在引文唯一存在且包含相应来源提示时接受。重新通读给定各章，按实际来源拆分segments并覆盖所有段落。亲历场景、新闻转述、明确回忆须分别核对。候选只是字面线索，不保证整个范围可知。没有来源返回missing/uncertain，不补写正文；只有不可能知道的事实才报告视角问题。每个segment的quote_paragraph必须位于其start与end之间。',
                        JSON_CONTRACT=dict(issues=[dict(chapter=retry_batch[0]['chapter'], quote='仅实际问题原文',
                            category='视角', defect_type='pov_leak', certainty='clear/uncertain',
                            reason='无法获知的依据', protected=False)], chapter_checks=source_quote_examples(revision,
                            [c['chapter'] for c in retry_batch]))))
                    retry = canonical_review(revision, retry or {})
                    replacement = [r for r in retry.get('chapter_checks', []) if isinstance(r, dict)
                        and r.get('chapter') in invalid_sources]
                    replaced = {r['chapter'] for r in replacement}
                    pov['chapter_checks'] = replacement + [r for r in pov.get('chapter_checks', [])
                        if r.get('chapter') not in replaced]
                    pov['issues'] = list(pov.get('issues', [])) + [i for i in retry.get('issues', [])
                        if isinstance(i, dict) and i.get('chapter') in invalid_sources]
                perspective_issues.extend(i for i in pov.get('issues', []) if isinstance(i, dict) and i.get('chapter') in numbers)
                perspective_checks.extend(i for i in pov.get('chapter_checks', []) if isinstance(i, dict) and i.get('chapter') in numbers)
                for decision in pov.get('lead_decisions', []):
                    if isinstance(decision, dict) and decision.get('status') == 'dismissed' and any(
                        anchored_quote(revision, n, decision.get('quote')) for n in numbers) and re.search(
                        r'告诉我|对我说|我猜|我推测|我以为|想起|回忆|我听', source_cues(decision.get('quote', ''))):
                        dismissed.add(decision.get('lead_id'))
            data['issues']=[{**i,'review_source':'perspective'} for i in perspective_issues]+[
                {**i,'review_source':i.get('review_source','editorial')} for i in data.get('issues',[]) if isinstance(i,dict)]
            # Preserve ordinary chapter checks; specialist results supersede
            # only chapters that actually received the specialist pass.
            checked_numbers={r.get('chapter') for r in perspective_checks}
            data['chapter_checks']=perspective_checks + [
                r for r in (data.get('chapter_checks') or []) if isinstance(r,dict) and r.get('chapter') not in checked_numbers]
            if committee is not None:
                committee["pov_supplement"] = dict(primary_batches=primary_batches, source_rechecks=source_rechecks,
                                                   elapsed_ms=round((perf_counter() - pov_started) * 1000, 2))
        issues = []
        for raw in data.get("issues",[]):
            if not isinstance(raw,dict):
                continue
            reason=raw.get('reason','')
            if isinstance(reason,str) and re.search(r'无越界|非越界|符合第一人称观察规则',reason) and not re.search(r'但是|但|却',reason):
                continue  # Normal check conclusions belong in chapter_checks, not issues.
            malformed=any(not isinstance(raw.get(k),str) for k in ("quote","category","reason"))
            if not isinstance(raw.get("target","body"),str):
                malformed=True
                raw={**raw,"target":"body"}
            raw={**raw,**{k:(raw.get(k) if isinstance(raw.get(k),str) else "") for k in ("quote","category","reason","suggestion")}}
            raw=normalize_issue(raw)
            issue = dict(raw, id=digest(raw),revision=revision["id"],status="pending",origin="model")
            # Never display model-invented secondary evidence as an actual source.
            related = raw.get("related_evidence", [])
            issue["related_evidence"] = [dict(chapter=e["chapter"], paragraph=anchored_quote(revision,e.get("chapter"),e.get("quote"),e.get('paragraph')),quote=e["quote"])
                for e in (related if isinstance(related,list) else []) if isinstance(e,dict) and anchored_quote(revision,e.get("chapter"),e.get("quote"),e.get('paragraph'))]
            n, p, quote = raw.get("chapter"), raw.get("paragraph"), raw.get("quote", "")
            if isinstance(n,str) and n.isdecimal():n=int(n)
            if isinstance(p,str) and p.isdecimal():p=int(p)
            issue.update(chapter=n,paragraph=p)
            valid = type(n) is int and 1 <= n <= len(anchored) and type(p) is int and 1 <= p <= len(anchored[n-1]["paragraphs"])
            valid = valid and isinstance(quote,str) and bool(quote) and quote in anchored[n-1]["paragraphs"][p-1]["text"]
            span=evidence_span(revision,n,quote,p)
            if span:
                issue.update(quote=span['quote'],paragraph=span['start'],paragraph_end=span['end']);valid=not malformed
            if not valid and type(n) is int and 1<=n<=len(anchored) and quote:
                matches=[item["id"] for item in anchored[n-1]["paragraphs"] if quote in item["text"]]
                if len(matches)==1:
                    issue.update(paragraph=matches[0],reported_paragraph=p)
                    valid=True  # Exact unique quote, same chapter and same pinned revision.
            if raw.get("target") in {"title","lead"}:
                field=raw["target"]
                valid=bool(quote) and quote in revision.get(field,book["title"] if field=="title" else book["plan"].get("lead",""))
                issue["chapter"]=0
            valid = valid and not malformed
            if not valid:
                issue["status"] = "invalid"
            elif raw.get("certainty") == "clear" and not raw.get("protected"):
                issue['grounded_pov']=grounded_pov(issue,revision,book)
                issue["status"] = "confirmed"
                if task == 'review' and not automatic_issue(issue):
                    issue['status']='pending'
                if task=='review' and conflicting_event_evidence(issue,revision):
                    issue.update(status='pending',evidence_disagreement=True)
                if str(raw.get("category","")).startswith("语言"):
                    # Literary preferences remain suggestions even if the model labels them clear.
                    issue["status"] = "pending"
                if raw.get("target") in {"title","lead"}:
                    issue["status"]="pending"  # Header edits remain explicit author actions.
            issues.append(issue)
        deduplicated={}
        for issue in issues:
            key=digest([issue.get('chapter'),issue.get('paragraph'),issue['category'],issue['quote']])
            if key in deduplicated and issue['status']!='invalid' and deduplicated[key]['status']!='invalid':
                existing=deduplicated[key]
                existing.setdefault('review_sources',[existing.get('review_source','editorial')]).append(issue.get('review_source','editorial'))
                if issue['status']=='confirmed':existing['status']='confirmed'
                for evidence in issue.get('related_evidence',[]):
                    if evidence not in existing['related_evidence']:existing['related_evidence'].append(evidence)
            else:
                deduplicated[key]=issue
        issues=list(deduplicated.values())
        if task != "compliance":
            for issue in issues:
                match = next((s for s in similarity if s["chapter"] == issue.get("chapter")
                    and s["paragraph"] == issue.get("paragraph") and s["quote"] == issue.get("quote")), None)
                if match:
                    issue["related_evidence"] = match["related_evidence"]
                    if issue['status']=='confirmed' and not automatic_issue(issue):issue['status']='pending'
            # Similarity is evidence for review, not permission to delete a passage.
            model_locations = {(i.get("chapter"), i.get("quote")) for i in issues if i["status"] != "invalid"}
            issues.extend(i for i in similarity if (i["chapter"], i["quote"]) not in model_locations)
            issues.extend(i for i in source_leads if i['id'] not in dismissed and (i['chapter'],i['quote']) not in model_locations)
            for action in length['chapters']:
                c=revision['chapters'][action['chapter']-1]
                raw=dict(chapter=c['number'],paragraph=1,quote=paragraphs(c['text'])[0],category='篇幅',
                    reason=f"全文实际{length['actual_chars']}字，目标{length['target_chars']}字；本章实际{action['actual_chars']}字，建议调整至{action['target_chars']}字。",
                    suggestion='保留必要事件、人物身份与结局，按本章分配做局部压缩或扩写，不机械截断。',
                    repair_target_chars=action['target_chars'],length_tolerance=length['tolerance'],certainty='clear',protected=False)
                issues.append(dict(raw,id=digest(raw),revision=revision['id'],status='confirmed',origin='machine'))
            for c in revision["chapters"]:
                n = c["number"]
                counts = Counter(p for p in paragraphs(c["text"]) if len(p)>25)
                for line,num in counts.items():
                    if num >= 3 and not deliberate_repeat(c['text'],line,job['instruction']):
                        raw = dict(chapter=n,paragraph=paragraphs(c["text"]).index(line)+1,quote=line,category="重复",reason=f"完整段落重复{num}次",suggestion="删除机械重复，保留一次及必要承接",certainty="clear",protected=False)
                        issues.append(dict(raw,id=digest(raw),revision=revision["id"],status="confirmed"))
        if task=='review':
            issues.extend(departure_issues(revision))
        adjudications=[]
        if task=='review' and workflow_review.enabled(job):
            issues,adjudications=workflow_review.adjudicate(self,job,book,revision,issues,op)
        retained = {(i.get("quote"),i.get("category")) for i in book["issues"] if i.get("status") == "retained"}
        for issue in issues:
            issue["requirements_hash"]=digest(book["brief"])
            issue["plan_hash"]=digest(book["plan"])
            if (issue.get("quote"),issue.get("category")) in retained:
                issue["status"] = "retained"
        repairs = sorted({i["chapter"] for i in issues if i["status"] == "confirmed"})
        coverage = coverage_report(revision, data, issues,require_segments=True,
            first_person=book['brief'].get('pov','第一人称') in {'第一人称','first_person'}) if task == "review" else []
        if task=='review' and workflow_review.enabled(job):
            coverage,discovered,new_adjudications=workflow_review.reconcile_coverage(self,job,book,revision,issues,coverage,op)
            issues.extend(discovered)
            adjudications.extend(new_adjudications)
            for issue in discovered:
                issue.update(requirements_hash=digest(book['brief']),plan_hash=digest(book['plan']))
            if job.get('workflow_input_revision') and book['brief'].get('pov','第一人称') in {'第一人称','first_person'}:
                initial=self.store.get('revisions',job['workflow_input_revision'])
                issues.extend(pov_regressions(revision,initial,book))
        for checked in coverage:
            if checked['pov']=='pass' and any(i['chapter']==checked['chapter'] and i.get('origin')=='pov_rule' and i['status']=='pending' for i in issues):
                checked.update(pov='uncertain',reason='仍有未排除的叙述来源线索')
        verification = verification_report(revision, verification_targets, data) if task == "review" else []
        if task=='review' and workflow_review.enabled(job):
            verification=workflow_review.reconcile_verifications(self,job,book,revision,verification_targets,verification,op)
        if task=='review' and workflow_review.enabled(job):
            issues,verification,new_checks=workflow_review.reconcile_verification_issues(
                self,job,book,revision,issues,verification_targets,verification,op)
            adjudications.extend(new_checks)
        else:
            for checked in verification:
                if checked["status"] != "unresolved" or not checked["paragraph"]:
                    continue
                original = next(t for t in verification_targets if t["id"] == checked["issue_id"])
                if original.get('origin') == 'model' and not automatic_issue(original):
                    continue
                if original.get('origin')=='model':
                    refreshed={**original,'quote':checked['quote'],'paragraph':checked['paragraph']}
                    refreshed['grounded_pov']=grounded_pov(refreshed,revision,book)
                    if not automatic_issue(refreshed):
                        continue
                if original.get("protected") or any(i.get("chapter") == checked["chapter"] and i.get("quote") == checked["quote"] and i.get("status") == "confirmed" for i in issues):
                    continue
                # Explicit, evidence-bound failure remains actionable within the same two-round cap.
                issues.append(dict(original, revision=revision["id"], quote=checked["quote"], paragraph=checked["paragraph"],
                    reason=checked["reason"], status="confirmed", requirements_hash=digest(book["brief"]), plan_hash=digest(book["plan"])))
        issues = expression_advisories(issues, revision) if task == 'review' else issues
        if committee is not None:
            verification.extend(dict(issue_id=i["id"], chapter=i["chapter"], paragraph=i["paragraph"],
                category=i["category"], quote=i["quote"], status="unresolved", reason=i["reason"],
                source_revision=revision["id"], revision=revision["id"])
                for i in issues if i.get("review_source") == "compliance_critic" and i["category"] == "合规"
                and i.get("committee_severity") in {"critical", "high"} and i["status"] == "pending")
        preview = deepcopy(job)
        finish_round_verification(preview, book, revision, verification)
        stop_pending = no_round_progress(preview, book, revision)
        manuscript_audit=None
        workflow_audit=None
        dependencies=impact_report(revision,data) if task=='review' else []
        if task=='review' and workflow_review.enabled(job) and not stop_pending and not any(i['status']=='confirmed' for i in issues):
            dependencies=workflow_review.dependency_checks(self,job,book,revision,dependencies,op)
        if task=='review':
            from ..editorial import automatic_audit, review_targets, plan_problems, manuscript_problems
            from ..repair_policy import revision_outcome
            current_report=dict(revision=revision['id'],content_hash=revision['hash'],coverage=coverage,
                verifications=verification,dependencies=dependencies,adjudications=adjudications)
            current_book={**book,'issues':issues,'quality_report':current_report}
            current_job={**job,'issues':issues,'quality_report':current_report}
            outcome=revision_outcome(current_job)
            prerequisites=not plan_problems(book['plan'],book['brief']) and not manuscript_problems(book,revision)
            final_continuation = bool(job.get('workflow_continuations')) and job['round']>=job.get('repair_round_limit',2)
            if workflow_review.enabled(job) and prerequisites and not stop_pending and (not any(i['status']=='confirmed' for i in issues) or final_continuation):
                manuscript_audit,workflow_audit=workflow_review.audit(self,job,current_book,revision,op)
            elif outcome['state']=='ready' and prerequisites and not stop_pending:
                audit_data=self.acceptance_call(job,op+':manuscript-audit',dict(
                    任务='核对当前版本全文，返回所有章节、六个维度及原问题处理结论。只用当前正文和标题导语作证据，历史问题描述不是当前事实。逐项pass/needs_change/uncertain；无法核验不可视为通过。判断重复须比较事件及新后果，不能把角色说法、普通动作、不同阶段的谈话当重复。summary不超过120字，每条reason不超过60字、quote不超过60字；每项一个当前证据即可，输出紧凑JSON。',
                    作者要求=book['brief'],本次要求=job['instruction'],稿件标题=revision.get('title'),
                    稿件导语=revision.get('lead'),正文=anchored,
                    历史问题描述=current_verification_context(review_targets(current_book),job['instruction']),
                    JSON_CONTRACT=dict(summary='整稿结论',
                        chapters=[dict(chapter=1,status='pass/needs_change/uncertain',reason='本章依据',
                            evidence=[dict(chapter=1,quote='当前原文')])],
                        dimensions=[dict(name='progression/continuity/evidence/reality/title_ending/language',
                            status='pass/needs_change/uncertain',reason='全文依据',evidence=[dict(chapter=1,quote='当前原文')])],
                        issue_decisions=[dict(id='历史问题id',status='resolved/dismissed/retained/needs_change/uncertain',
                            reason='处理依据',evidence=dict(chapter=1,quote='当前原文'))])))
                manuscript_audit=audit_data
        def commit(db,current,target):
            if task == 'review':
                current['review_reuse'] = remember_chapter_checks(current, target, revision, data, coverage, issues)
                if reused_pov:
                    stats = current.setdefault('efficiency_stats', {})
                    stats['pov_chapters_reused'] = stats.get('pov_chapters_reused', 0) + len(reused_pov)
                    self.store.event(db, job['id'], 'chapter_checks_reused',
                        chapters=[r['chapter'] for r in reused_pov], revision=revision['id'])
            if task == "review":
                current["quality_report"] = dict(revision=revision["id"], content_hash=revision["hash"],
                    memory_hash=digest(revision['facts']),
                    requirements_hash=digest(book["brief"]), plan_hash=digest(book["plan"]),
                    coverage=coverage, verifications=verification, dependencies=dependencies,length=length,
                    event_leads=sum(i.get('origin')=='event_memory' for i in issues))
                if committee is not None:
                    current["quality_report"]["committee"] = committee
                if plan_valid(current.get('author_edit_plan'),target,revision):
                    current['quality_report']['author_edit_scope']={
                        k:current['author_edit_plan'].get(k,[]) for k in
                        ('changed_chapters','model_refresh_chapters','local_index_chapters','review_chapters','rebound_check_chapters')}
                if current.get('author_edit_refresh_stats'):
                    current['quality_report']['author_edit_refresh_stats']=deepcopy(current['author_edit_refresh_stats'])
                if workflow_review.enabled(current):
                    current['quality_report'].update(adjudications=adjudications,workflow_audit=workflow_audit or {})
                current.setdefault("quality_history", []).append(current["quality_report"])
                target["quality_report"] = current["quality_report"]
                resolved = {v["issue_id"] for v in verification if v["status"] in {"resolved","dismissed"}}
                current["verification_targets"] = [t for t in verification_targets if t["id"] not in resolved]
                self.store.event(db,job["id"],"quality_checked",revision=revision["id"],coverage=coverage,verifications=verification)
            retained_now={(i.get("quote"),i.get("category")) for i in target.get("retained_issues",[])}
            for issue in issues:
                if (issue.get("quote"),issue.get("category")) in retained_now:
                    issue["status"]="retained"
            verified_ids={r['issue_id'] for r in verification if r.get('status') in {'resolved','dismissed'}}
            for key,failed in list(current.get('failed_repairs',{}).items()):
                pending=[i for i in failed.get('issues',[]) if i['id'] not in verified_ids]
                if not pending and failed.get('issues'):
                    current['failed_repairs'].pop(key)
                    self.store.event(db,current['id'],'failed_repair_obsolete',chapter=failed['chapter'],
                        reason='本轮当前原文复查已逐项解决或撤回原指控，未修改正文或补验收')
                elif pending:failed['issues']=pending
            repairs=repairable_chapters(current,target,revision,[i for i in issues
                if not current.get('chapter_scope') or i['chapter'] in current['chapter_scope']])
            repair_limit = current.get('repair_round_limit', 2)
            if current["round"]<repair_limit:
                repairs=sorted(set(repairs)|set(repairable_chapters(current,target,revision,
                    [dict(i,status='confirmed') for i in current.get('unapplied_author_requests',[])])))
            issues.extend(current.get("unapplied_author_requests",[]))
            target["issues"] = issues
            current["issues"] = issues
            if task == 'review':
                remember_review(current, target, revision)
                finish_round_verification(current, target, revision, verification)
                if no_round_progress(current, target, revision):
                    return commit_stop(self, db, current, target, revision, 'no_verified_progress')
            if workflow_review.enabled(current):
                current['workflow_phase']='repair' if repairs and current['round']<repair_limit else 'finish'
            if repairs and current["round"] < repair_limit and task != "compliance" and current['kind']!='review':
                change(current,stage="repair",repair_queue=repairs,round=current["round"]+1)
                begin_round(current, target, revision)
            elif task != 'compliance' and current['kind']!='review' and (failed := failed_chapters(current)):
                begin_supplement(current, failed)
                begin_round(current, target, revision)
                target['issues'] = current['issues']
                self.store.event(db, job['id'], 'chapter_supplement_started', chapters=failed)
            else:
                current["stage"] = "finish"
            if task=='review':
                from ..editorial import automatic_audit
                from ..repair_policy import revision_outcome
                audit=automatic_audit(target,revision,dict(manuscript_audit=manuscript_audit),revision_outcome(current))
                if audit:
                    target.setdefault('editorial_acceptance_history',[]).append(audit)
                    target['editorial_acceptance']=audit
                    self.store.event(db,job['id'],'manuscript_acceptance',state=audit['state'],revision=revision['id'],origin=audit['origin'])
            return {"issues":len(issues)}
        self.store.node_commit(job["id"],op,commit)
        return state

    def review_supplement(self, state, job, book, revision):
        """Use durable local acceptance results; do not reopen whole-book review."""
        op = f"{job['id']}:local-review:{revision['id']}:{digest(job.get('supplement_attempts',{}))}"
        if self.store.operation(op):
            return state
        report = deepcopy(job.get('quality_report') or {})
        previous = report.get('revision')
        scope = job.get('supplement_scope') or job['local_review_scope']
        targets = job.get('verification_targets', [])
        rows = {r['issue_id']:r for r in report.get('verifications', [])}
        resolved = set()
        for number in scope:
            chapter = revision['chapters'][number-1]
            candidates = [v for v in job.get('repair_validations', []) if v.get('chapter')==number and
                          v.get('applied') and v.get('after_hash')==digest(chapter['text'])]
            validation = candidates[-1]['report'] if candidates else {}
            for target in [t for t in targets if t['chapter']==number]:
                checks = [r for r in validation.get('effective_issue_checks',validation.get('issue_checks', [])) if r.get('issue_id')==target['id']]
                check = checks[0] if len(checks)==1 else {}
                paragraph = anchored_quote(revision, number, check.get('quote'))
                proven = validation.get('unapproved_change') is False and check.get('preserved') is True and paragraph
                status = check.get('status') if proven and check.get('status') in {'resolved','unresolved'} else 'uncertain'
                detailed=[r for r in validation.get('request_report',[]) if r['issue_id']==target['id']]
                if detailed and any(r['status']!='resolved' for r in detailed) and status=='resolved':
                    status='unresolved' if any(r['status']=='unresolved' for r in detailed) else 'uncertain'
                if any(i['id']==target['id'] for i in job.get('unapplied_author_requests', [])):
                    status = 'unresolved'
                if status == 'resolved':
                    resolved.add(target['id'])
                rows[target['id']] = dict(issue_id=target['id'], chapter=number,category=target.get('category'),
                    status=status, quote=check.get('quote','') if paragraph else '',paragraph=paragraph,
                    reason=check.get('reason') or '定向补救未取得可靠验收依据',revision=revision['id'],
                    source_revision=target.get('revision'))
        report.update(revision=revision['id'], content_hash=revision['hash'], memory_hash=digest(revision['facts']),
            requirements_hash=digest(book['brief']), plan_hash=digest(book['plan']),
            scope='chapter_supplement' if job.get('supplement_scope') else 'chapter_revision', checked_chapters=scope, previous_report_revision=previous,
            verifications=list(rows.values()),length=length_report(revision,book,job.get('chapter_scope')))
        # Local patch acceptance cannot certify whole-chapter POV coverage.
        prior_coverage = report.get('coverage') or [dict(chapter=c['number'],pov='unchecked',
            reason='没有该章的整章核对记录',revision=revision['id']) for c in revision['chapters']]
        changed={v['chapter'] for v in job.get('repair_validations',[]) if v.get('applied') and
                 v.get('chapter') in scope and v.get('after_hash')==digest(revision['chapters'][v['chapter']-1]['text'])}
        report['coverage'] = [dict(r, pov='unchecked', reason='本章经过局部修订，整章视角仍待复核')
                              if r['chapter'] in changed else r for r in prior_coverage]
        for row in report.get('dependencies', []):
            if any(number < row['chapter'] for number in changed):
                row.update(status='unchecked',quote='',reason='前章补救后的承接需要重新核对')
        def commit(db, current, target):
            current['quality_report'] = report
            current.setdefault('quality_history', []).append(report)
            target['quality_report'] = report
            current['verification_targets'] = [t for t in targets if t['id'] not in resolved]
            current['issues'] = [dict(i,status='resolved') if i['id'] in resolved else i for i in current.get('issues', [])]
            by_id = {i['id']:i for i in target.get('issues',[])}
            by_id.update({i['id']:i for i in current['issues']})
            target['issues'] = list(by_id.values())
            current['stage'] = 'finish'
            if workflow_review.enabled(current) and current.get('supplement_scope'):
                current['supplement_scope']=[]
                current['post_supplement_review']=True
                current['stage']='review'
            if not current.get('supplement_scope') and (failed := failed_chapters(current)):
                begin_supplement(current,failed)
                self.store.event(db,job['id'],'chapter_supplement_started',chapters=failed)
            self.store.event(db, job['id'], 'chapter_supplement_checked',chapters=scope,resolved=list(resolved))
            return {'scope':scope, 'resolved':len(resolved)}
        self.store.node_commit(job['id'], op, commit)
        return state

