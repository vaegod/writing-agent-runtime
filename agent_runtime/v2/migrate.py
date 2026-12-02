"""Idempotent copy-only migration. Run with --apply after inspecting preview."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import time
from pathlib import Path

from ..config import load_settings
from .store import Store, digest, encode
from .gateway import Gateway, snapshot
from .engine import normalize_plan


def split_body(text):
    parts=re.split(r"(?m)^\s*(?:#{1,3}\s*)?(\d+)\s*$",text)
    chapters=[]
    for i in range(1,len(parts),2):
        chapters.append(dict(number=int(parts[i]),text=parts[i+1].strip(),complete=bool(parts[i+1].strip())))
    if not chapters and text.strip():
        chapters=[dict(number=1,text=text.strip(),complete=True)]
    return chapters


def import_history(store,book_id,folder,state):
    """May be replayed to enrich an already migrated book without changing its pointers."""
    with store.tx() as db:
        book=store.get("books",book_id,db)
        existing={v.get("source"):v for r in db.execute("SELECT data FROM revisions WHERE book_id=?",(book_id,)) if (v:=json.loads(r[0]))}
        package=state.get("input",{}).get("automatic",{}).get("package",{})
        for history in existing.values():
            if str(history.get("source","")).startswith("legacy") and "title" not in history:
                history.update(title=package.get("title") or book["title"],lead=package.get("lead", ""))
                store.put("revisions",history["id"],history,db)
        for path in sorted((folder/".agent"/"simple_versions").glob("*.json")):
            source="legacy_history:"+path.stem
            entry=json.loads(path.read_text(encoding="utf-8-sig"))
            number=entry.get("chapter_number")
            content=entry.get("content","")
            if not isinstance(number,int) or not content.strip():
                continue
            if source in existing:
                history=existing[source]
                if "legacy_chapter" not in history:
                    history.update(legacy_chapter=number,original_created_at=entry.get("created_at"))
                    store.put("revisions",history["id"],history,db)
                continue
            base=store.get("revisions",book["accepted"],db)
            chapters=list(base["chapters"])
            if not 1<=number<=len(chapters):
                continue
            chapters[number-1]=dict(number=number,text=content,complete=True)
            candidate,version=book["candidate"],book["version"]
            history=store.revision(db,book,chapters,source=source,complete=base["complete"])
            history.update(legacy_chapter=number,original_created_at=entry.get("created_at"))
            store.put("revisions",history["id"],history,db)
            book["candidate"],book["version"]=candidate,version
        row=db.execute("SELECT id FROM jobs WHERE book_id=? ORDER BY rowid LIMIT 1",(book_id,)).fetchone()
        if row:
            job_id=row[0]
            for index,response in enumerate(state.get("model",{}).get("responses",[])):
                key=f"legacy:{job_id}:{index}"
                call=dict(id=key,job_id=job_id,status="legacy_record",task=response.get("stage","历史调用"),
                          model=state.get("model",{}).get("model",""),response=dict(usage=response.get("usage",{})),
                          provenance=response,manifest=[],note="旧记录导入，不重复计入任务预算")
                db.execute("INSERT OR IGNORE INTO calls VALUES(?,?,?)",(key,job_id,encode(call)))
        store.put("books",book_id,book,db)


def migrate(root,apply=False):
    root=Path(root).resolve()
    sources=sorted((root/"短篇").glob("*/.agent/state.json"))
    report=[]
    settings=load_settings(root)
    store=Store(root) if apply else None
    for source in sources:
        state=json.loads(source.read_text(encoding="utf-8-sig"))
        folder=source.parent.parent
        body=folder/"正文.md"
        text=body.read_text(encoding="utf-8-sig") if body.exists() else ""
        entry=dict(run_id=state["run_id"],source=str(folder),body_hash=digest(text),chapters=len(split_body(text)),applied=False)
        report.append(entry)
        if not apply:
            continue
        imported=next((b for b in store.all("books") if b.get("legacy",{}) and b["legacy"].get("run_id")==state["run_id"]),None)
        if imported:
            import_history(store,imported["id"],folder,state)
            if "narrator_name" not in imported["brief"]:
                match=re.search(r"我是([\u4e00-\u9fff]{2,4})[，。]",text)
                with store.tx() as db:
                    b=store.get("books",imported["id"],db)
                    b["brief"]["narrator_name"]=state.get("input",{}).get("narrative_contract",{}).get("narrator_name") or (match.group(1) if match else "")
                    b["version"]+=1
                    store.put("books",b["id"],b,db)
            if "author_notes" not in imported["brief"]:
                with store.tx() as db:
                    b=store.get("books",imported["id"],db)
                    setting=folder/"设定.md"
                    b["brief"]["author_notes"]=setting.read_text(encoding="utf-8-sig") if setting.exists() else ""
                    b["version"]+=1
                    store.put("books",b["id"],b,db)
            entry["already_imported"]=True
            entry["book_id"]=imported["id"]
            continue
        if state.get("input",{}).get("automatic",{}).get("active"):
            raise ValueError("旧任务仍标记为运行中，先停止旧执行器并核实状态")
        backup=store.folder/"legacy-backup"/folder.name
        if not backup.exists():
            shutil.copytree(folder,backup)
        if digest((backup/"正文.md").read_text(encoding="utf-8-sig"))!=entry["body_hash"]:
            raise ValueError("旧稿备份校验失败")
        inp=state.get("input",{})
        old_plan=inp.get("simple_plan",{})
        brief=dict(premise=inp.get("premise","导入故事"),genre=inp.get("genre_hint") or "",
                   pov="第一人称",ending="",constraints="保留已确认的人物身份、核心动机与结局",
                   chapter_count=inp.get("chapter_count") or max(1,entry["chapters"]),target_chars=inp.get("target_chars") or 12000)
        setting=folder/"设定.md"
        brief["author_notes"]=setting.read_text(encoding="utf-8-sig") if setting.exists() else ""
        narrator=inp.get("narrative_contract",{}).get("narrator_name")
        match=re.search(r"我是([\u4e00-\u9fff]{2,4})[，。]",text)
        brief["narrator_name"]=narrator or (match.group(1) if match else "")
        package=inp.get("automatic",{}).get("package",{})
        title=package.get("title") or old_plan.get("title") or folder.name
        book=store.create_book(title,brief)
        plan=dict(title=title,lead=package.get("lead",""),chapters=[
            dict(number=i+1,goal=c.get("goal") or c.get("title") or "保留已有剧情",target_chars=1000)
            for i,c in enumerate(old_plan.get("sections",[]))])
        if len(plan["chapters"]) != brief["chapter_count"]:
            plan["chapters"]=[dict(number=i+1,goal="保留已有剧情并依据原大纲承接",target_chars=1000) for i in range(brief["chapter_count"])]
        plan=normalize_plan(plan,brief)
        with store.tx() as db:
            book["plan"]=plan
            book["legacy"]={**entry,"backup":str(backup),"state":state}
            original=store.revision(db,book,split_body(text),source="legacy_original",complete=entry["chapters"]==brief["chapter_count"])
            book["accepted"]=original["id"]
            relative=inp.get("automatic_revision",{}).get("working_path")
            if relative:
                working=(folder/relative).resolve()
                if working.is_relative_to(folder.resolve()) and working.is_file():
                    candidate=split_body(working.read_text(encoding="utf-8-sig"))
                    store.revision(db,book,candidate,source="legacy_working",complete=len(candidate)==brief["chapter_count"])
            # Preserve history in the immutable backup and import readable chapter snapshots.
            for oldfile in sorted((folder/".agent"/"simple_versions").rglob("*.md")):
                oldtext=oldfile.read_text(encoding="utf-8-sig")
                if not oldtext.strip():
                    continue
                oldcandidate=book["candidate"]
                store.revision(db,book,split_body(oldtext),source=str(oldfile.relative_to(folder)),complete=False)
                book["candidate"]=oldcandidate
            store.put("books",book["id"],book,db)
        old_budget=state.get("model",{}).get("budget",{})
        budget=dict(base_calls=old_budget.get("max_calls",80),hard_calls=old_budget.get("max_calls",80),
                    base_tokens=old_budget.get("max_tokens",2000000),hard_tokens=old_budget.get("max_tokens",2000000),hard_cost=None)
        gateway=Gateway(store,settings)
        job=store.create_job(book["id"],book["version"],"revise","继续旧稿修订，保留原稿，仅生成候选",budget,
                             "migration:"+state["run_id"],snapshot(root,gateway.defaults()))
        job["budget"].update(calls=old_budget.get("attempts",0),tokens=old_budget.get("charged_tokens",0))
        with store.tx() as db:
            job.update(status="paused",stage="review",legacy_partial=inp.get("simple_text_pending"),
                       error="旧稿已导入，未自动续写或采纳。原审稿意见仅作历史参考。")
            store.put("jobs",job["id"],job,db)
        entry.update(applied=True,book_id=book["id"],budget=job["budget"])
        import_history(store,book["id"],folder,state)
    return report


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    print(encode(migrate(Path(__file__).parents[2],args.apply)))
