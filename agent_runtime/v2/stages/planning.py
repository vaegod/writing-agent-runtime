from __future__ import annotations
from langgraph.types import interrupt
from ..primitives import digest
from ..lifecycle import change
from ..runtime_helpers import normalize_plan


class PlanningStage:
    def plan(self, state):
        job, book, revision = self.load(state)
        op = f"{job['id']}:plan:{digest(book['brief'])}"
        if self.store.operation(op):
            return state
        brief = book["brief"]
        data = self.gateway.structured(job["id"], op, "plan", dict(
            作者要求=brief, 作者暂定标题=book["title"], 本次要求=job["instruction"], 已有正文=revision["chapters"],
            任务=f"生成完整故事计划，按每章场景复杂度和需完成的事件分配篇幅，不机械均分；复杂度相近时可接近。每个场景是一个独立推进单元，写清开始、结束与新增变化；每个场景再拆成1–4个有序节拍，每个节拍必须带来动作、信息、关系或后果变化，不能只换句式或地点。参考每场约{brief.get('scene_chars',1600)}字，不能仅换地点重演同一事件，不为凑场景数新增支线。章节目标总字数符合要求，不强制固定情节公式。保留已写章节及作者明确确定的结局。生成标题不等于作者确定结局。每个核心结果必须有对应人物、必要前提、正文可建立的依据和发生时间；区分指责、推测、已发生事实。现实题材不能把撒泼或犯罪嫌疑当成精神疾病诊断，把住院作为惩罚，或凭一场争吵自动判全部财产归主角。结局无法从主线成立时调整模型生成的标题和结局，不补造隐藏诊断、证人或犯罪。各章只推进一个新事件，已经完成的选择后面写执行及后果。",
            JSON_CONTRACT={"title":"标题","lead":"导语","narrator_name":"第一人称叙述者姓名或称谓",
                           "characters":[{"name":"姓名或称谓","role":"身份","motivation":"动机","relationships":["与其他人物的关系"]}],"ending":"结局", "causal_checks":[{"outcome":"核心结果","subject":"承担结果的人物","prerequisites":"必要前提","established_chapters":[1],"status":"supported/uncertain","reason":"依据或缺口"}], "chapters":[
                {"number":1,"goal":"核心事件与目标","scene_tasks":[{"event":"本场发生的新事件","before":"开始状态","after":"结束状态","new_information":"新增信息、选择或后果","preserve":"不能改变的设定","location":"地点","information_source":"direct/reported/remembered/inferred","source_evidence":"既有正文中的来源；新写亲历场景可说明我如何在场，不能凭空编转述","narrator_present":True,"weight":1,"beats":[{"action":"本节拍中的动作","change":"动作带来的信息或关系变化","consequence":"节拍结束状态","preserve":"必须保留的事实","weight":1}]}],"information":"信息变化",
                 "emotion":"情绪变化","connection":"前后承接","forbidden_future":"不能提前写的事件","target_chars":1000,"length_reason":"本章篇幅与场景任务的关系"}]}))
        existing = (book.get("plan") or {}).get("chapters", [])[:len(revision["chapters"])]
        data = normalize_plan(data, brief, existing)
        def commit(db, current, target):
            if target.get("plan"):
                target["plan_history"].append(target["plan"])
            target["plan"] = data
            target["title"] = data.get("title") or target["title"]
            target["version"] += 1
            change(current,stage="approve", status="waiting_author")
            return {"plan":digest(data)}
        self.store.node_commit(job["id"], op, commit)
        return state


    def approve(self, state):
        if self.store.get("jobs",state["job_id"])["stage"]=="approve":
            self.store.update_job(state["job_id"],status="waiting_author")
        interrupt({"type":"outline", "message":"确认大纲后将自动完成正文与有限修订"})
        return state

