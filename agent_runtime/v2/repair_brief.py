"""Concrete edit requests with historical plans kept separate from instructions."""
import re
from .primitives import digest
from .repair_policy import chapter_instruction
from .quality import locate_before


def sentences(text):
    result, part, stack = [], [], []
    pairs = {'“':'”', '‘':'’', '「':'」', '『':'』'}
    for char in text:
        part.append(char)
        if char in pairs:
            stack.append(pairs[char])
        elif stack and char == stack[-1]:
            stack.pop()
        if char in '。；;\n' and not stack:
            if ''.join(part).strip():
                result.append(''.join(part).strip())
            part = []
    if ''.join(part).strip():
        result.append(''.join(part).strip())
    return result


def edit_requests(issues, instruction, number):
    result = []
    for issue in issues:
        if issue.get('origin') != 'author':
            instruction=issue.get('suggestion') or issue.get('reason') or ''
            if issue.get('category')=='视角':
                instruction=('修正本项及其所属连续场景的知情范围；删除原稿没有来源的私下细节，保留原稿已有来源支持的关键事件。'
                    '允许删除无来源的完整远处场景；无需另外解释这些已删除信息如何传回主角，不要为保留原段制造简报、采访或新对白。'
                    '不得添加新闻、听说、证人、转述或猜测作为新来源；已有来源只支持原稿明确写明的内容。'
                    '纠正主角自称时，同时统一本段及相邻段落的相关指代，保留其他人物身份。')
            if issue.get('category')=='重复':
                instruction=('删除确证的重复入录或无新后果的事件重演，保留首次发生及其结果，只做必要的局部承接。'
                    '不要以新物件、新动作、新支线或改写的抒情段替代原重复内容，不只是换措辞再演一次。')
            result.append(dict(id=issue['id'], issue_id=issue['id'],
                instruction=instruction,
                quote=issue.get('quote',''), paragraph=issue.get('paragraph'),
                paragraph_end=issue.get('paragraph_end',issue.get('paragraph')),kind='change'))
            continue
        text = chapter_instruction(issue.get('suggestion') or issue.get('reason') or instruction, number)
        lines = text.splitlines()
        scoped = [line for line in lines if re.match(r'\s*(?:\d+[.、]\s*)?第\d',line)]
        # Chapter clauses become tasks; all surrounding global author rules
        # remain in the brief rather than being dropped or repeated per task.
        parts = sentences('\n'.join(scoped) if scoped else text)
        parts = [p for p in parts if chapter_instruction(p, number).strip() or
                 number in [int(n) for n in re.findall(r'第(\d+)章',p)]]
        seen = set()
        for part in parts:
            if part in seen:
                continue
            seen.add(part)
            boundary = bool(re.match(r'^(?:\d+[.、]\s*)?(?:保留|保持|不得|不要|不能|禁止|全文保持|全文目标)', part))
            result.append(dict(id=issue['id'] if len(parts)==1 else issue['id']+':'+digest(part)[:12],
                issue_id=issue['id'],instruction=part,kind='boundary' if boundary else 'change'))
    return result


def request_report(requests, validation, text, require_no_regression=False):
    rows = validation.get('request_checks', [])
    rows = rows if isinstance(rows,list) else []
    issue_rows = validation.get('issue_checks', [])
    issue_rows = issue_rows if isinstance(issue_rows,list) else []
    result = []
    for request in requests:
        matching = [r for r in rows if isinstance(r,dict) and r.get('request_id')==request['id']]
        # Single-task old responses are compatible; a generic issue result
        # cannot certify multiple independent edits.
        if not matching and sum(r['issue_id']==request['issue_id'] for r in requests)==1:
            matching = [r for r in issue_rows if isinstance(r,dict) and r.get('issue_id')==request['issue_id']]
        if not matching:
            matching = [r for r in issue_rows if isinstance(r,dict) and r.get('issue_id')==request['id']]
        row = matching[0] if len(matching)==1 else {}
        quote = row.get('quote','')
        from .repair_references import paragraph_quote
        pinned=paragraph_quote(text,row.get('evidence'))
        quote=((quote if pinned and quote==pinned else None) if 'evidence' in row else locate_before(text,quote)) if isinstance(quote,str) and quote else None
        evidence = bool(quote)
        status = row.get('status') if evidence and row.get('preserved') is True and row.get('status') in {'resolved','unresolved'} else 'uncertain'
        if status=='resolved' and require_no_regression and row.get('no_regression') is not True:
            status='uncertain'
        result.append(dict(request_id=request['id'],issue_id=request['issue_id'],instruction=request['instruction'],
            status=status,preserved=row.get('preserved'),quote=quote if evidence else '',reason=row.get('reason') or '未取得本项任务的有效验收依据'))
    return result


def aggregate_checks(requests, validation, text, require_no_regression=False):
    """Bind exact task ids to their known parent; missing evidence never passes."""
    report=request_report(requests, validation, text,require_no_regression)
    proof=validation.get('preservation_quote','')
    # A deliberately retained refrain may occur more than once. It can prove
    # preservation, but cannot serve as a unique changed-fact/request anchor.
    proof=(proof if proof in text else locate_before(text,proof)) if isinstance(proof,str) and proof else None
    preservation=validation.get('unapproved_change') is False and bool(proof)
    if proof:validation['preservation_quote']=proof
    checks=[]
    for issue_id in dict.fromkeys(r['issue_id'] for r in requests):
        group=[r for r in report if r['issue_id']==issue_id]
        status='resolved' if group and all(r['status']=='resolved' for r in group) else 'unresolved' if any(r['status']=='unresolved' for r in group) else 'uncertain'
        quote=next((r['quote'] for r in group if r['quote']),proof if preservation else '')
        # Use a genuine, unique paragraph excerpt for the parent-level display.
        quote=next((line for line in quote.splitlines() if line and text.count(line)==1),quote)
        checks.append(dict(issue_id=issue_id,status=status,preserved=preservation and not any(r['preserved'] is False for r in group),
            quote=quote,reason='逐项验收：'+str(sum(r['status']=='resolved' for r in group))+'/'+str(len(group))+'项通过，其余保留未解决或待核验状态'))
    return checks, report


def aligned_task(number, original, requests):
    return dict(number=number,goal='逐项执行本次修订任务，不重新演出已发生的情节',
        requests=requests,target_chars=original.get('target_chars'),
        preserve='保留未获本次作者要求授权改变的人物身份、动机、结局及无关段落',
        plan_rule='旧章节计划仅供理解历史意图；与本次作者要求冲突的旧节拍、结论或后果不作为必须保留的任务。无法在授权范围内处理的结局冲突须报告，不能用新诊断或新事实强行圆回。')
