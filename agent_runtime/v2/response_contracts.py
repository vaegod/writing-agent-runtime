"""Provider-independent structured response validation."""
import re
from .model_format import parse_json


class ResponseContracts:
    def parse(self,result,task,payload):
        if result.get("finish_reason") in {"length","format_loop","content_filter"}:
            raise ValueError("响应没有正常完整结束")
        text=re.sub(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$","",result["text"].strip())
        data,repaired=parse_json(text)
        if not isinstance(data,dict):raise ValueError("须返回JSON对象")
        # One-to-one batch maps may be normalized only when the input explicitly
        # requests case ids. This is not an ordinary manuscript-review fallback.
        examples=payload.get('独立故事')
        if task=='review' and isinstance(examples,list) and examples:
            expected={e.get('case_id') for e in examples if isinstance(e,dict)}
            if set(data)==expected and all(isinstance(v,dict) and set(v)=={'issues'} and isinstance(v['issues'],list) for v in data.values()):
                data=dict(issues=[dict(case_id=e['case_id'],issues=data[e['case_id']]['issues']) for e in examples]);repaired=True
        if task=="extract" and "facts" not in data and isinstance(data.get("extracted_data"),list):
            data={"facts":data["extracted_data"]}
        key={"plan":"chapters","extract":"facts","review":"issues","pov_review":"issues","compliance":"issues",
             "repair":"patches","compression_plan":"segments","repair_check":"issue_checks","manuscript_audit":"chapters",
             "issue_adjudicate":"decisions","history_adjudicate":"issue_decisions","dependency_review":"dependency_checks","verification_adjudicate":"verifications",
             "metadata_repair":"changes","metadata_check":"checks"}.get(task)
        if task=='repair_check' and 'request_checks' in payload.get('JSON_CONTRACT',{}):
            key='request_checks' if isinstance(data.get('request_checks'),list) else 'issue_checks'
        if key and (not isinstance(data.get(key),list) or any(not isinstance(item,dict) for item in data[key])):
            raise ValueError("结构化字段不符合契约")
        for optional in ("chapter_checks","verifications","dependency_checks","lead_decisions","request_checks","unresolved_requests","causal_checks","fact_checks","dimensions","issue_decisions","decisions"):
            if optional in data:
                if data[optional] is None:data[optional]=[]
                if not isinstance(data[optional],list) or any(not isinstance(item,dict) for item in data[optional]):
                    raise ValueError("核对列表格式不符合契约")
        if task=="plan":
            if len(data["chapters"])!=payload["作者要求"]["chapter_count"] or any(not c.get("goal") for c in data["chapters"]):
                raise ValueError("章节数量或目标不符合要求")
            if any(not isinstance(data.get(k,""),str) for k in ("title","lead","ending","narrator_name")):
                raise ValueError("标题、导语、结局和叙述者须为文本")
        if task=="scene_select" and (type(data.get("selected")) is not int or data["selected"] not in {0,1} or
                                    not isinstance(data.get("quote"),str) or not data["quote"]):
            raise ValueError("候选选择与引文须符合契约")
        if task=='repair_check':
            if type(data.get('unapproved_change')) is not bool:
                raise ValueError('缺少必需布尔字段unapproved_change；请与request_checks同时返回')
            if not (isinstance(data.get('preservation_quote'),str) or isinstance(data.get('preservation_evidence'),dict)):
                raise ValueError('缺少必需字段preservation_evidence或preservation_quote；请引用修改后保留必要事件的真实段落')
        if task == 'repair':
            contract=payload.get('JSON_CONTRACT') or {}
            if 'patches' in contract and 'replacement' not in contract and data.get('replacement'):
                raise ValueError('本次只允许局部patches，不能返回replacement；用before_evidence选择原文，删除时after明确为空字符串')
            for patch in data['patches']:
                if not isinstance(patch.get('after'), str):
                    raise ValueError('每个补丁必须明确返回字符串after；删除使用空字符串，缺失不能当作删除')
                if 'before_evidence' in patch:
                    from .repair_references import range_quote
                    chapter = payload.get('当前章节') or {}
                    selected = range_quote(chapter.get('text', ''), patch['before_evidence'], chapter.get('number'))
                    if not selected or patch.get('before') and patch['before'] != selected:
                        total=len([p for p in chapter.get('text','').splitlines() if p.strip()])
                        raise ValueError(f'before_evidence必须选择当前第{chapter.get("number")}章1至{total}之间的有效整数段落范围，不能与before矛盾；旧意见的范围不能替代当前段落编号')
        if task=='metadata_check' and type(data.get('unapproved_change')) is not bool:
            raise ValueError('缺少必需布尔字段unapproved_change；请与checks同时返回')
        return data,repaired
