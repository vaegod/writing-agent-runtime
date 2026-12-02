"""Replan unwritten chapters while preserving the adopted story."""
from copy import deepcopy
import json
import re

from .story_state import body_sections, text_hash
from .models import utc_now
from .default_budget import refresh_default_budget


class PlanAdjustmentMixin:
    def _resize_plan(self, state, store, *, chapter_count, target_chars, instruction, revision):
        if state.input.get("automatic_revision",{}).get("status") in {"running","blocked","ready"}:
            raise ValueError("请先统一采用或放弃整稿修订候选，再调整规划。")
        if state.input.get("workflow_mode") != "simple" or revision != state.revision:
            raise ValueError("任务版本已变化，请刷新后再调整。")
        if state.status in {"running", "cancelling", "cancelled"} or state.input.get("automatic", {}).get("active"):
            raise ValueError("生成期间不能调整章节，请先等待完成或处理当前任务。")
        if type(chapter_count) is not int or not 1 <= chapter_count <= 12:
            raise ValueError("章节数应为1至12。")
        target_chars = state.input["target_chars"] if target_chars is None else target_chars
        if type(target_chars) is not int or not 100 <= target_chars <= 1_000_000:
            raise ValueError("总目标字符数应为100至1000000。")
        if not isinstance(instruction, str) or len(instruction) > 6000:
            raise ValueError("调整要求不能超过6000字符。")
        if (state.input.get("simple_transaction") or state.input.get("simple_text_pending")
                or state.input.get("simple_pending", {}).get("kind") == "draft"):
            raise ValueError("请先继续生成、完成提交或放弃未完成片段，再调整章节安排。")
        body = self._artifact_text(state, "body", allow_missing=True)
        chapters = body_sections(body)
        written = len(chapters)
        if set(chapters) != set(range(1, written + 1)):
            raise ValueError("已写章节编号不连续，请先检查正文。")
        if chapter_count < written:
            raise ValueError(f"已有{written}章正文，不能减少到{chapter_count}章；本操作不会删除已写章节。")
        written_chars = sum(len(re.sub(r"\s", "", text)) for text in chapters.values())
        if chapter_count > written and target_chars <= written_chars:
            raise ValueError(f"已写正文有{written_chars}个字符，请提高总目标字符数，为未写章节留出篇幅。")
        old_count, old_target = state.input["chapter_count"], state.input["target_chars"]
        if (old_count == chapter_count and old_target == target_chars and not instruction.strip()
                and not state.input.get("plan_adjustment")):
            return state
        plan = state.input.get("simple_plan")
        if written and (not plan or len(plan["sections"]) < written):
            raise ValueError("当前大纲与已写章节不匹配，请先检查任务。")
        if state.input.get("simple_pending"):
            report = store.report_path(f"outline_before_resize_{state.revision}")
            report.write_text(json.dumps(state.input["simple_pending"], ensure_ascii=False), encoding="utf-8")
            state.input.pop("simple_pending", None)
        for checkpoint in state.checkpoints:
            if checkpoint.get("name") == "outline" and checkpoint.get("status") == "pending":
                checkpoint.update(status="superseded", decision_at=utc_now())
        state.input.pop("pending_stage_goal", None)
        state.input.pop("pending_stage_prompt", None)
        state.input.update(chapter_count=chapter_count, target_chars=target_chars, simple_export_stale=True)
        if state.input.get("automatic", {}).get("reports"):
            state.input["automatic"]["review_stale"] = True
        refresh_default_budget(state, self.settings)
        state.draft["next_section"] = written + 1
        if plan and chapter_count > written:
            state.input["plan_adjustment"] = {
                "written_count": written, "protected_sections": deepcopy(plan["sections"][:written]),
                "existing_sections": deepcopy(plan["sections"]), "title": plan["title"],
                "body_hash": text_hash(body),
                "setting_hash": text_hash(self._artifact_text(state, "setting", allow_missing=True)),
                "instruction": instruction.strip(), "created_at": utc_now(),
            }
            state.phase, state.status = "outline", "created"
            state.input["simple_notice"] = f"新安排已保存，已写{written}章保持不变。请重新规划并确认未写章节的大纲。"
        elif plan:  # Only unwritten chapters are removed; there is nothing to regenerate.
            plan.update(sections=plan["sections"][:written], section_count=written)
            self._set_artifact(state, store, "outline", "大纲.md", self._outline_document(plan["sections"]))
            state.input.pop("plan_adjustment", None)
            state.phase, state.status = "submission", "created"
            state.input["simple_notice"] = "已移除未写章节的安排，已写正文保持不变。可检查收尾、修改或重新导出。"
        else:
            state.phase, state.status = "outline", "created"
            state.input["simple_notice"] = "新章节数和总目标字符数已保存，请生成大纲。"
        store.save(state)
        store.event("chapter_plan_changed", state, old_count=old_count, new_count=chapter_count,
            old_target=old_target, new_target=target_chars, written_count=written)
        return state

    @staticmethod
    def _outline_document(sections):
        return "\n".join(f"{s['number']}. {s['title']}\n{s['goal']}" for s in sections)

    def _advance_plan_adjustment(self, state, store, prompt):
        adjustment = state.input["plan_adjustment"]
        def check_adopted():
            if (text_hash(self._artifact_text(state, "body", allow_missing=True)) != adjustment["body_hash"]
                    or text_hash(self._artifact_text(state, "setting", allow_missing=True)) != adjustment["setting_hash"]):
                raise ValueError("已写正文或设定在调整期间发生变化，请重新保存章节安排后再规划。")
        check_adopted()
        written = adjustment["written_count"]
        pending = state.input.get("simple_pending")
        if pending is None:
            feedback = prompt or state.input.get("last_feedback")
            if feedback == "重试当前步骤":
                feedback = None
            payload = self._simple_json(state, "simple_outline_resize",
                "只重排未写章节，延续已写正文的事实、人物关系和已确认设定。不得重写已写章节、标题或设定。"
                "sections只包含待写的章节，编号从first_unwritten到chapter_count。章名不超过20字，goal不超过150字。"
                "根据remaining_target_chars分配剩余情节与收尾，不机械重复已写事件。",
                {"chapter_count": state.input["chapter_count"], "first_unwritten": written + 1,
                 "target_chars": state.input["target_chars"],
                 "remaining_target_chars": max(0, state.input["target_chars"] - sum(
                    len(re.sub(r"\s", "", t)) for t in body_sections(self._artifact_text(state, "body", allow_missing=True)).values())),
                 "existing_sections": adjustment["existing_sections"],
                 "written_context": self._simple_context(state, number=written + 1),
                 "author_instruction": adjustment["instruction"], "feedback": feedback},
                {"sections": [{"number": written + 1, "title": "string", "goal": "string"}]})
            sections = payload.get("sections")
            if (not isinstance(sections, list) or len(sections) != state.input["chapter_count"] - written
                    or any(not isinstance(s, dict) or type(s.get("number")) is not int or s["number"] != written + i + 1
                        or not isinstance(s.get("title"), str) or not s["title"].strip()
                        or not isinstance(s.get("goal"), str) or not s["goal"].strip()
                        for i, s in enumerate(sections))):
                raise ValueError("新大纲必须只包含指定编号的未写章节，已写正文保持不变。")
            pending = {"kind": "plan_adjustment", "sections": sections}
            state.input["simple_pending"] = pending
            store.save(state)
        check_adopted()
        sections = adjustment["protected_sections"] + pending["sections"]
        state.input["simple_plan"] = {"title": adjustment["title"], "sections": sections, "section_count": len(sections)}
        self._set_artifact(state, store, "outline", "大纲.md", self._outline_document(sections))
        state.input.pop("simple_pending", None)
        self._simple_outline_checkpoint(state)
        store.save(state)
