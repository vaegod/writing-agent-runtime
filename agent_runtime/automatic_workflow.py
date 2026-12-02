"""Server-side progression, read-only reviews, and explicit author checkpoints."""
import json
from pathlib import Path
import re
import uuid

from .models import utc_now
from .locking import file_lock
from .provider import ProviderError
from .story_state import body_sections, text_hash
from .tools import ToolError
from .writing_quality import quote_matches


class AutomaticPaused(ValueError):
    pass


def audit_findings(payload, chapters, *, lead, setting):
    accepted, rejected = [], []
    issues = payload.get("issues")
    if not isinstance(issues, list) or not isinstance(payload.get("summary"), str):
        raise ValueError("审查回复缺少summary或issues，未修改正文。")
    for issue in issues:
        valid = isinstance(issue, dict)
        if valid:
            source = issue.get("source", "body")
            n, quote = issue.get("chapter_number"), issue.get("quote")
            target = chapters.get(n, "") if source == "body" and type(n) is int else lead if source == "lead" else setting if source == "setting" else ""
            valid = ((source == "body" and type(n) is int and n >= 1 or source in {"lead", "setting"} and n == 0)
                and quote_matches(quote,target)
                and issue.get("severity") in {"BLOCK", "FIX", "REVIEW"}
                and all(isinstance(issue.get(k), str) and issue[k].strip() for k in ("reason", "suggestion")))
        (accepted if valid else rejected).append(issue)
    return {"summary": payload["summary"], "issues": accepted, "unverified_issues": rejected}


class AutomaticWorkflowMixin:
    def _automatic_fingerprint(self, state):
        return text_hash(json.dumps({"story": self._simple_fingerprint(state),
            "target": state.input["target_chars"], "chapters": state.input["chapter_count"],
            "title": state.input.get("simple_plan", {}).get("title"),
            "lead": state.input.get("automatic", {}).get("package", {}).get("lead", "")}, ensure_ascii=False, sort_keys=True))

    def _check_automatic_pause(self, state):
        if state.input.get("automatic", {}).get("active") and (Path(state.project_dir) / ".agent" / "pause.request").exists():
            raise AutomaticPaused("自动推进已暂停，已保存的进度可继续。")

    def _automatic_prepare(self, state, store, revision, *, review, compliance, force_review=False, repair=True):
        if state.input.get("workflow_mode") != "simple" or state.revision != revision:
            raise ValueError("任务版本已变化，请刷新后启动自动推进。")
        old = state.input.get("automatic", {})
        repair = repair and self.settings.writing_quality_checks
        pending_revision = state.input.get("automatic_revision",{})
        resuming_revision = pending_revision.get("status") in {"running","blocked"}
        if pending_revision.get("status") == "ready":
            raise ValueError("修订候选已完成，请统一采用或放弃后再开始。")
        if old.get("active") or state.status in {"running", "cancelling", "cancelled"} or (
                state.status == "waiting_approval" and not (repair and state.phase == "submission")):
            raise ValueError("任务正在运行、已取消或等待确认，不能重复启动。")
        objective_bad = False
        if resuming_revision:
            self._revision_source_guard(state)
        if self.settings.writing_quality_checks:
            from .story_state import body_sections
            body=self._artifact_text(state,"body",allow_missing=True)
            if len(body_sections(body))==state.input["chapter_count"]:
                report=self._writing_quality(state,store)
                objective_bad = not report["passed"]
                if not report["passed"]:
                    if not repair:
                        raise ValueError("现稿存在已确认的重复、篇幅或视角问题，请启用自动修订或先修订相关章节。")
        if state.input.get("simple_batch_transaction"):
            raise ValueError("请先恢复未完成的修订稿采用操作。")
        if state.input.get("simple_text_pending", {}).get("operation") == "rewrite" and not resuming_revision:
            raise ValueError("请先完成或放弃修改候选，再自动推进。")
        for checkpoint in state.checkpoints:
            if checkpoint.get("name") == "final_submission" and checkpoint.get("status") == "pending":
                checkpoint["status"] = "superseded"
        marker = store.agent_dir / "pause.request"
        marker.unlink(missing_ok=True)
        automatic = {**old, "active": True, "token": uuid.uuid4().hex,
            "review_enabled": review, "compliance_enabled": compliance, "repair_enabled":repair,"reason": "",
            "started_at": utc_now(), "steps": 0, "pause_requested": False}
        state.input["automatic"] = automatic
        if force_review:
            automatic["reports"] = {}
        state.status = "running"
        if resuming_revision:
            pending_revision["status"] = "running"
            if force_review:
                if state.input.get("simple_text_pending"):
                    raise ValueError("请先完成或放弃正在生成的修订章节，再重新审稿。")
                pending_revision["reports"] = {}
                automatic["stage"] = "revision_editorial"
        elif repair and objective_bad:
            automatic["stage"] = "revision_plan"
        elif state.phase == "outline":
            automatic["stage"] = "outline"
        elif state.phase == "draft":
            automatic["stage"] = "package" if not automatic.get("package") else "writing"
        else:
            state.phase = "submission"
            automatic["stage"] = "package" if not automatic.get("package") else "editorial"
        store.save(state)
        store.event("automatic_started", state, review=review, compliance=compliance)
        return state

    def _automatic_package(self, state, store):
        automatic = state.input["automatic"]
        plan = state.input["simple_plan"]
        plan_hash = text_hash(self._artifact_text(state, "outline") + self._artifact_text(state, "setting") + plan["title"])
        if automatic.get("package_hash") == plan_hash and automatic.get("package"):
            return
        payload = self._simple_json(state, "automatic_package",
            "为当前故事提供10个不同的标题候选和3版导语。既有标题保持原样，候选只供作者参考，不评分、不声称流量。"
            "每版导语150至200个非空白字符，直接呈现关系、核心危机和阅读悬念，不泄露结局，不虚构设定之外的事实。",
            {"title": plan["title"], "premise": state.input["premise"],
             "setting": self._artifact_text(state, "setting"), "outline": self._artifact_text(state, "outline"),
             "existing_body_tail": self._artifact_text(state, "body", allow_missing=True)[-6000:]},
            {"title_options": ["string"], "lead_options": ["string"]},
            skill_phase="package", skill_names=("fanqie-hit-short-story",))
        titles, leads = payload.get("title_options"), payload.get("lead_options")
        if (not isinstance(titles, list) or not 1 <= len(titles) <= 10
                or not all(isinstance(t, str) and t.strip() for t in titles)
                or not isinstance(leads, list) or len(leads) != 3
                or not all(isinstance(t, str) and 150 <= len(re.sub(r"\s", "", t)) <= 200 for t in leads)):
            raise ValueError("标题导语格式或长度不符合本次要求，正文未修改。")
        if text_hash(self._artifact_text(state, "outline") + self._artifact_text(state, "setting") + plan["title"]) != plan_hash:
            raise ValueError("规划在导语生成期间发生变化，未采纳旧上下文的导语。")
        automatic["package"] = {"title": plan["title"], "lead": leads[0], "title_options": titles, "lead_options": leads}
        automatic["package_hash"] = plan_hash
        self._set_artifact(state, store, "title_lead", "标题导语.md",
            "# 标题\n" + plan["title"] + "\n\n# 主导语\n" + leads[0]
            + "\n\n# 备选导语\n" + "\n\n".join(leads[1:]) + "\n\n# 标题候选\n" + "\n".join(titles))
        store.save(state)

    def _automatic_review(self, state, store, kind, *, report_group=None):
        automatic = state.input["automatic"]
        body = self._artifact_text(state, "body")
        setting = self._artifact_text(state, "setting")
        lead = automatic.get("package", {}).get("lead", "")
        fingerprint = self._automatic_fingerprint(state)
        group = automatic if report_group is None else report_group
        reports = group.setdefault("reports", {})
        if reports.get(kind, {}).get("fingerprint") == fingerprint:
            return
        if len(body) > 80000:
            raise ValueError("当前全文过长，需分段审查；已写正文保留，自动推进暂停。")
        chapters = body_sections(body)
        nominal = state.input["target_chars"] / state.input["chapter_count"]
        lengths = [{"chapter_number": n, "chars": len(re.sub(r"\s", "", text)),
            "outside_target_band": not nominal * .6 <= len(re.sub(r"\s", "", text)) <= nominal * 1.8}
            for n, text in chapters.items()]
        static = None
        if kind == "compliance":
            if "compliance_preflight" in self.tools.names():
                result = self._run_tool(state, store, "compliance_preflight", "review",
                    {"path":report_group["working_path"] if report_group is not None else state.artifacts["body"]})
                static = result.to_dict()
            else:
                static = {"skipped": True, "reason": "当前工具环境未提供静态预检；不声称检查通过"}
        instruction = ("按编辑方法论审查全文，检查情节兑现、稳定视角、因果、重复、人物声音及去AI味问题。"
            "只出诊断和最小修改建议，不改正文、不要求固定羞辱、证据物件或反转次数。"
            if kind == "editorial" else
            "依据本机保存的番茄内容规范审查全文，只报告风险，不承诺过审，不宣称已核实最新平台规则。")
        payload = self._simple_json(state, f"automatic_{kind}", instruction +
            "body是唯一受审正文，original_body仅用于核对核心主线；旧稿的循环、错句和截断不属于修订后body。"
            "每项quote只引用相应source当前文本的一小段，最多160字符；对比资料写入reason，不得拼接不同版本。"
            "最多报告8项实际问题。每项必须附正文、导语或设定中的逐字引用；正文引用必须注明正确章号。"
            "source取body、lead或setting。正文章号从1起，导语和设定使用0。不要把机械长度提示直接当作语义矛盾。",
            {"check_kind": kind, "body": body, "setting": setting, "lead": lead,
             "original_body":(Path(state.project_dir)/report_group["original_path"]).read_text(encoding="utf-8") if report_group is not None else "",
             "narrative_contract":self._narrative_contract(state),
             "lengths": lengths, "total_target": state.input["target_chars"], "static_preflight": static},
            {"summary": "string", "issues": [{"source": "body", "chapter_number": 1, "quote": "exact quote",
                "category": "voice|plot|prose|content", "severity": "FIX|REVIEW|BLOCK", "reason": "string", "suggestion": "string"}]},
            skill_phase="revision" if kind == "editorial" else "review",
            skill_names=("fanqie-hit-short-story",) if kind == "editorial" else ("story-fanqie-compliance",))
        if self._automatic_fingerprint(state) != fingerprint:
            raise ValueError("正文在审查期间发生变化，报告不会用于新稿，请重新审查。")
        report = {**audit_findings(payload, chapters, lead=lead, setting=setting),
            "fingerprint": fingerprint, "lengths": lengths, "static_preflight": static, "created_at": utc_now()}
        prefix = "revision" if report_group is not None else "automatic"
        path = store.report_path(f"{prefix}_{kind}_{fingerprint[:12]}")
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        reports[kind] = report
        latest = store.reports_dir / f"{'revision_' if report_group is not None else ''}{kind}_latest.md"
        self._atomic_text(latest,self._automatic_report_text(kind, report))
        if report_group is None:
            state.artifacts[f"automatic_{kind}"] = str(latest.relative_to(Path(state.project_dir)))
        store.save(state)

    @staticmethod
    def _automatic_report_text(kind, report):
        lines = ["# " + ("编辑审稿与去AI味检查" if kind == "editorial" else "本机合规检查"), report["summary"]]
        for issue in report["issues"]:
            lines.extend([f"\n## {issue['severity']} · 第{issue['chapter_number']}章 · {issue.get('category', '')}",
                issue["quote"], issue["reason"], "建议：" + issue["suggestion"]])
        if report["unverified_issues"]:
            lines.append("\n存在未能匹配原文的模型判断，需人工复核，不作为自动改稿依据。")
        static = report.get("static_preflight")
        if static:
            lines.append("\n静态预检：" + ("未执行，需另行检查" if static.get("skipped") else "未发现确定性阻断，仍需语义审查" if static.get("ok") else "存在阻断或运行错误，需人工复核"))
        lines.append("\n## 机器字数提示")
        lines.extend(f"第{row['chapter_number']}章：{row['chars']}字符" + ("，篇幅建议复核" if row["outside_target_band"] else "") for row in report["lengths"])
        lines.append("\n报告仅供本次范围的人工判断，不代表文学质量或平台过审保证。")
        return "\n\n".join(lines)

    def _automatic_one_step(self, state, store):
        automatic = state.input["automatic"]
        self._check_cancel(state)
        self._check_automatic_pause(state)
        stage = automatic["stage"]
        if stage == "outline":
            self._simple_advance(state, store)
            if state.status == "waiting_approval":
                automatic.update(active=False, reason="等待大纲确认")
        elif stage == "package":
            self._automatic_package(state, store)
            automatic["stage"] = "writing" if state.phase == "draft" else "editorial"
        elif stage == "writing":
            self._simple_advance(state, store)
            if state.phase == "submission":
                automatic["stage"] = "editorial"
        elif stage == "editorial":
            if automatic["review_enabled"]:
                self._automatic_review(state, store, "editorial")
            automatic["stage"] = "compliance"
        elif stage == "compliance":
            if automatic["compliance_enabled"]:
                self._automatic_review(state, store, "compliance")
            automatic["stage"] = "repair_check" if automatic.get("repair_enabled") else "confirmation"
        elif stage == "repair_check":
            try:
                self._require_writing_quality(state,store)
                automatic["stage"] = "confirmation"
            except ValueError:
                automatic["stage"] = "revision_plan"
        elif stage == "revision_plan":
            self._revision_plan(state,store)
        elif stage == "revision_writing":
            self._revision_write_one(state,store)
        elif stage == "revision_editorial":
            self._revision_review(state,store,"editorial")
            automatic["stage"] = "revision_compliance" if automatic["compliance_enabled"] else "revision_plan"
        elif stage == "revision_compliance":
            self._revision_review(state,store,"compliance")
            automatic["stage"] = "revision_plan"
        elif stage == "revision_confirmation":
            self._revision_finish(state,store)
        elif stage == "confirmation":
            self._require_writing_quality(state,store)
            if set(body_sections(self._artifact_text(state,"body"))) != set(range(1,state.input["chapter_count"]+1)):
                raise ValueError("正文尚未覆盖全部计划章节，无法进入终稿确认。")
            automatic.update(active=False, final_fingerprint=self._automatic_fingerprint(state), reason="等待终稿确认", review_stale=False)
            state.phase, state.status = "submission", "waiting_approval"
            state.checkpoints.append({"name":"final_submission", "status":"pending", "created_at":utc_now()})
        else:
            raise ValueError("自动推进阶段无效，请恢复任务后重试。")
        self._check_automatic_pause(state)
        if automatic["active"]:
            state.status = "running"
        automatic["steps"] += 1
        store.save(state)
        store.event("automatic_step_completed", state, stage=stage)
