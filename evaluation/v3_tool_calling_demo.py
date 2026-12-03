"""Isolated multi-chapter evidence retrieval runs for the continuity critic."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_runtime.config import load_settings
from agent_runtime.v2.control import chars
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.model_transport import chat_sampling_options
from agent_runtime.v2.primitives import digest, encode
from agent_runtime.v2.review_committee import run_chapter_continuity
from agent_runtime.v2.store import Store
from agent_runtime.v2.story_graph import StoryGraphRepository
from agent_runtime.v2.trace import trace_span
from evaluation.v3_committee_benchmark import _BenchmarkLedger, _nonnegative, _profile, _write_text_safe


ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Case:
    id: str
    people: tuple[str, ...]
    chapters: tuple[str, ...]
    history_chapter: int
    history_quote: str
    current_quote: str
    state_change: dict
    expected_defect: bool = True


SEAL_HISTORY = "林覃收起唯一的黄铜封签，放进了随身的内袋。"
SEAL_CURRENT = "从上午交接开始，唯一的黄铜封签始终由周岚随身保管，期间无人转交。"
WATCH_HISTORY = "十四点至十四点半，许梨一直在北岸灯房值守，门禁记录显示她没有离开。"
WATCH_CURRENT = "同一天下午十四点十五分，许梨本人在南站柜台签收了纸质清单。"


CASES = (
    Case(
        id="seal_custody", people=("林覃", "周岚"), history_chapter=1,
        history_quote=SEAL_HISTORY, current_quote=SEAL_CURRENT,
        state_change=dict(entity="黄铜封签", entity_kind="item", attribute="holder", operation="set",
                          value="林覃", value_kind="person", temporal_scope="current"),
        chapters=(
            SEAL_HISTORY + """
晨雾还压在码头边。卸货的推车在轮渡停稳前就候在黄色线外，仓库地面留着昨夜拖洗的水痕。林覃让司机绕开地秤，把空筐先送进左侧的待检区。墙上贴的库位图已经卷边，地图上的蓝色区域和今天实际排队的位置不再相同。

周岚翻开值班册核对到货的先后顺序。她没有把预计时间当成实际时间，给每张尚未到站的单子留了白格。传达室的电话响了三遍，第三遍才找到慢慢往回走的值班员。林覃没有催他，只把柜台外的矮凳搬到了干处。

交接结束后，两人决定先整理残损外箱，再核算今天空出的冷藏位。雨棚底下有人提出把到货晚的架子整体挪到门边，周岚试了一下距离，发现叉车转弯时会卡住，便改为先清掉一条走道。第一拨司机在门口等结果，仓库里一时静了下来。""",
            """中午的窗口排起长队，午餐盒送到门边时已经凉了一半。两份预约单的运输单位同名，号码只差最后一位。周岚没有凭印象登记，她把每份单子的车牌和卸货批次分开抄在小纸上，请司机自己核对签字处。几分钟后，原来的排队次序果然需要调整。

林覃去北侧架子向验收员说明这批货的堆放情况。他沿途看到一只外箱的底角已经受潮，先请搬运员换一只空筐支撑，免得继续挤在轮架边。有人催问能不能直接归入损耗，他让对方等内层核对完成再填原因。直到收货台确认箱内数量一致，外箱问题才单独记在交接单上。

日光从仓库门口慢慢退开，室内温度开始往下走。两人把临时调度写成一张短清单，只保留仍待处理的三件事。没有结束的项目继续留在窗口里，签了字的单据则平码进抽屉，等晚班来时按号码逐张核实。""",
            """傍晚前，调度员通知轮渡会比原定时间早走十五分钟。原先约好最后一车到时再核账，现在只好先封存已经点清的批次。周岚走到窗边确认牌上的发车时间，再把需要提前的两车名单发给调度员。扩音器里同时响起两条不同线路的通知，司机们停下来等她说清楚是哪一班。

林覃拿着划掉了错误批次的清单跑了一趟地秤，回来时袖口沾了灰。他没有继续沿用午前那张临时登记，而是从最新的签字单重新合计。差额来自两只尚未返回的空筐，和实际验收的货量无关。账面数字对上后，两人仍留出一栏写明空筐何时送回。

晚班的人提前到了，先问哪条走道可以让叉车从库底开出来。周岚带他绕了一圈，指出雨棚下临时堆放的位置和一排尚未入账的物品。等新班认清边界，她才收拾桌上各张联单，准备在最后复核时统一填表。""",
            """复核开始时，窗口前的人群已散。林覃把受潮的外箱记录放到台面上，周岚用另一张干纸垫在底下，免得旧表上的水痕印到新联单。值班员逐条读出批次号码，叫两人各自查看手里的签字单。

""" + SEAL_CURRENT + """

周岚把这段交接经过写入晚班登记，随后请晚班员检查空筐的归还栏。林覃在一旁核对两份表的号码，发现其中一张只差一个晚班签字。他把那张单独夹在值班册最外面，方便下一轮无须翻找。最后一车离开后，雨棚下的灯终于可以关掉。""",
        ),
    ),
    Case(
        id="watch_location", people=("许梨", "赵闻"), history_chapter=2,
        history_quote=WATCH_HISTORY, current_quote=WATCH_CURRENT,
        state_change=dict(entity="许梨", entity_kind="person", attribute="location", operation="set",
                          value_kind="place", value="北岸灯房", temporal_scope="current"),
        chapters=(
            """清晨的站台上还没拉开上客护栏。工作人员用一块旧布盖住刚换下来的时刻表，等值班室确认日期才贴出新的一页。赵闻拿到了临时通行证，却发现正反面颜色和去年的不同，便先回去核对今天的入口名单。站台上的手推车朝外排着，留出一条让清洁车经过的窄道。

许梨把前一天积下的设备登记搬到桌边。有两页纸因为潮气粘在一起，撕开会看不清本来的笔迹，她找来一只旧木夹把纸摊开，等水印散掉再做副本。抄录员问她要不要直接整理成一张全新的表，她说应该先保留旧页的顺序，免得有人误把两次更换当成一次。

午饭前，巡检计划终于分到各处。路过南站和留守灯房的安排用了不同颜色，谁临时替班都要写在原名单旁边。广播正在调试，喇叭里的声音断断续续。赵闻确认远处能听清后才把试播关掉，走回窗口去收上午的回执。""",
            WATCH_HISTORY + """
灯房外的玻璃被风吹得轻轻发响。早一班把一只手电放在门内第三层架子，许梨按交接单找到它，先检查电池再照了一遍刻度盘。外面的日色看起来很亮，屋里最靠后的两排开关却只能靠灯光分辨。她把操控区的纸箱移到出门不碍脚的地方。

新的登记册比旧的少了一个确认栏。许梨没有自行把签字写进空白页，而是给当天巡检项目单独附了回执。值班台的钥匙留在托盘里，雨衣挂在右边的钩子上，换班的人一进门就能找到。门外有人敲了一下窗户，她挥手让对方等半分钟，把正在核对的那页先夹起来。

这半小时的任务结束后，值班的人才开始收拾。外头的风比午前更大，雨衣吹得直贴门柱。许梨看过下一页的安排，把剩下几支干笔收在记事本旁边，从门内往外指点后来的人看墙上的巡检图。""",
            """赵闻带过来的清单摆在柜台上，四角用旧的夹板压住。几家供货单位使用同一规格的白纸，不从编号看，几乎分不清哪张属于哪一班。柜台员先核了批次，再把复印件装入三个不同的透明袋，交给对应窗口的同事向内传递。走廊内可以听见滚轮碾过砖缝的响声。

赵闻没有把交接记录写在清单背面，怕以后复印时看不见。他从办公室领了一张空的记事纸，把仍需返还的物品列出来，连同联络方式夹在袋口。快递员来时提了两次时间，第一次说还在途中，第二次说已经到门边。赵闻让他站在黄线外，等柜台确认空位才领进去。

下午来站的乘客少了，窗口却一直没有清空。有人找遗失物，有人补付款证明，柜员一个个核对证件和日期。清单很快送到负责核账的人手里，原件则留在登记簿旁边，等对方仔细看过，再按照常规放进晚班的待归档夹。""",
            """天色转阴以后，站务员把外头的引导牌挪近入口，免得下雨时行人看不见。下午多出来的一张登记单仍缺少交接员的签名，赵闻绕了两趟才找到负责收那批物品的窗口。他让柜员先核查登记编号，编号吻合后再追查实物走向，避免为了一张纸把早先的流程全重新跑一遍。

临时存放区旁边的小屋漏了一点水，门卫把一张矮桌推到干处，先腾出地面给人走路。赵闻原本打算把待装订的稿页放在那里，看到裤脚已经溅湿，便改放到里间的木柜上。新接班的人没有看过上面两次审核的标注，他从最早那一页讲起，让对方在纸边做自己的索引。

走廊尽头亮起一盏白灯，报时广播很轻，只有离得近的人听清了。赵闻趁窗口暂时没人把各联单复核一遍，确认票夹和柜台账上使用的是同一套编号。等下一班车停稳，窗口的人就要先去处理到站的箱子，他便把尚未填写的签收项留到汇总时再记。""",
            """夜班汇总时，赵闻重新打开当天的值班册。周围人的声音比白天低了，只有打印机还在反复送纸。他核了一遍每张清单的编号，正准备把待归档的那份压进夹子，柜台员拿来一张完整的签收页，请他照上面的经过写入汇总。

""" + WATCH_CURRENT + """

赵闻把签收人和时间抄进当天的归档栏。柜台员去关走廊的灯，他在玻璃门反光里看到最后一辆货运手推车停进了雨棚。剩下的交账单已经分好袋，只等外侧窗口的人回来盖章。办公室空下来以后，他才把手边那杯冷掉的水喝完。""",
        ),
    ),
)


def _seed_case(store, case, remaining, profiles, source_root):
    chapters = [dict(number=i, text=text.strip(), complete=True) for i, text in enumerate(case.chapters, 1)]
    brief = dict(premise="分章审稿验证", chapter_count=len(chapters),
                 target_chars=sum(chars(chapter["text"]) for chapter in chapters), pov="第三人称")
    book = store.create_book("多章工具审稿验证", brief)
    with store.tx() as db:
        book = store.get("books", book["id"], db)
        book["plan"] = dict(characters=[{"name": name} for name in case.people], chapters=[
            dict(number=c["number"], goal="检查当前章来源", target_chars=chars(c["text"])) for c in chapters
        ])
        history = store.revision(db, book, chapters[:-1])
        source = chapters[case.history_chapter - 1]
        fact = dict(chapter=case.history_chapter, paragraph=1, kind="event", quote=case.history_quote,
                    content=case.history_quote, source_hash=digest(source["text"]), source_revision=history["id"],
                    status="author_confirmed", event_mode="occurrence", temporal_scope="current",
                    state_changes=[case.state_change])
        revision = store.revision(db, book, chapters, facts=[fact], complete=True)
    StoryGraphRepository(store).ensure(revision, book["plan"], book["brief"])
    budget = dict(base_calls=5, hard_calls=5, base_tokens=120000, hard_tokens=240000, hard_cost=remaining)
    job = store.create_job(book["id"], book["version"], "review", "", budget, "tool-demo-" + case.id,
                           snapshot(source_root, profiles), review_mode="committee")
    return store.get("books", book["id"]), job, revision


def _offline_transport(case, *, hybrid=False):
    """Respond to the actual ToolMessages produced by the continuity loop."""
    def respond(profile, messages, output, json_mode, task):
        payload = json.loads(messages[-1]["content"])
        transcript = payload["对话"]
        incoming = [json.loads(row["content"]) for row in transcript if row["role"] == "tool"]
        manuscript = json.loads(next(row["content"] for row in transcript if row["role"] == "user"))
        assert manuscript == {"人物名录": list(case.people), "正文": manuscript["正文"]}
        (chapter,) = manuscript["正文"]
        assert chapter["chapter"] == len(case.chapters)
        assert case.history_quote not in encode(manuscript)
        assert task == "continuity_critic" and json_mode and payload["tool_choice"] == "auto"
        if not incoming:
            if hybrid:
                data = dict(content="", tool_calls=[dict(name="search_historical_chapters",
                    args=dict(query=case.current_quote, before_chapter=len(case.chapters)))])
            else:
                data = dict(content="", tool_calls=[dict(name="query_story_graph",
                    args=dict(person_name=case.people[0], end_chapter=case.history_chapter))])
        elif len(incoming) == 1:
            if hybrid:
                source = next(row for row in incoming[0]["hits"] if case.history_quote in row["content"])
                source_chapter = source["chapter"]
            else:
                assert any(row["quote"] == case.history_quote for row in incoming[0]["evidence"])
                source_chapter = case.history_chapter
            data = dict(content="", tool_calls=[dict(name="get_chapter_excerpt",
                args=dict(chapter=source_chapter, start_paragraph=1, end_paragraph=1, max_chars=300))])
        else:
            evidence = incoming[1]
            assert evidence["excerpt"] == case.history_quote
            target = next(p for p in chapter["paragraphs"] if case.current_quote in p["text"])
            data = dict(content=encode(dict(findings=[dict(
                critic_role="continuity_critic", category="continuity", severity="high",
                chapter=chapter["chapter"], paragraph_anchor=target["id"], quote=case.current_quote,
                issue_summary="当前章陈述和已核对的历史状态冲突。",
                evidence_refs=[dict(chapter=evidence["chapter"], paragraph_anchor=evidence["anchors"][0]["paragraph"],
                                    quote=evidence["excerpt"])], suggested_action="manual_review",
            )] if case.expected_defect else [])), tool_calls=[])
        text = encode(data)
        return dict(text=text, finish_reason="stop", served_model=profile["model"],
                    usage={"prompt_tokens": 200, "completion_tokens": 100, "total_tokens": 300})
    return respond


def _has_verified_finding(case, issues, tools):
    sources = [source for tool in tools if tool["outcome"] == "ok"
               for source in tool["payload"].get("result", {}).get("sources", [])
               if source["chapter"] == case.history_chapter and source["paragraph"] == 1]
    for issue in issues:
        if (issue["chapter"] != len(case.chapters) or issue["category"] != "因果"
                or not (case.current_quote in issue["quote"] or issue["quote"] in case.current_quote)):
            continue
        for ref in issue["related_evidence"]:
            if (ref["chapter"] == case.history_chapter and ref["paragraph"] == 1 and len(ref["quote"]) >= 8
                    and any(ref["quote"] in source["quote"] or source["quote"] in ref["quote"] for source in sources)):
                return True
    return False


def _run_case(store, gateway, case, budget, dry_run, profiles, root, *, hybrid=False):
    book, job, revision = _seed_case(store, case, budget, profiles, root)
    gateway.transport = None
    if dry_run:
        gateway.transport = _offline_transport(case, hybrid=True) if hybrid else _offline_transport(case)
    job = store.claim(job["id"])
    with trace_span(store, job["id"], "review", "worker", "stage", node="continuity", chapter=len(case.chapters)) as span:
        review = run_chapter_continuity(gateway, job, book, revision, len(case.chapters), hybrid=hybrid)
        stats = review["committee"]["roles"]["continuity_critic"]
        if stats["error"]:
            span["outcome"] = "error"
        store.update_job(job["id"], status="recoverable_error" if stats["error"] else "completed",
                         error=stats["error"], stage="review" if stats["error"] else "finish")
    trace = store.job_trace(job["id"])
    findings = review["issues"]
    verified = _has_verified_finding(case, findings, trace["tool_calls"])
    return dict(case_id=case.id, chapter_count=len(case.chapters), target_chapter=len(case.chapters),
                manuscript_chars=sum(chars(c) for c in case.chapters), input_chapters=[len(case.chapters)],
                history_source_chapter=case.history_chapter, status=trace["status"], error=stats["error"],
                elapsed_ms=next(row["duration_ms"] for row in trace["spans"] if row["kind"] == "stage"),
                tool_calls=stats["tool_calls"], verified_finding=verified, findings=findings,
                expected_defect=case.expected_defect, input_tokens=stats["input_tokens"],
                budget_used_rmb=trace["budget"]["cost"], trace=trace)


def _markdown(report):
    lines = ["# 长文历史证据工具调用", "",
             f"模式为 **{report['mode']}**，模型为 **{report['model']}**。",
             f"累计估算预算 ¥{report['max_budget_rmb']:.2f}，计入预算 ¥{report['budget_used_rmb']:.6f}。",
             "模型初始正文仅含待审章，历史证据通过只读工具获取。"]
    for row in report["results"]:
        lines.extend(["", f"## {row['case_id']}", "",
                      f"全稿 {row['chapter_count']} 章、{row['manuscript_chars']} 字，待审第 {row['target_chapter']} 章。",
                      f"工具调用 **{row['tool_calls']}** 次，实际阶段耗时 **{row['elapsed_ms']:.3f} ms**。",
                      f"带历史证据的审稿结论为 **{'已核实' if row['verified_finding'] else '待核实'}**。", ""])
        if row["error"]:
            lines.append(f"运行状态为 {row['error']}。")
        for tool in row["trace"]["tool_calls"]:
            data = tool["payload"]
            lines.append(f"- **{data['tool_name']}**，{tool['duration_ms']:.3f} ms。"
                         f" 参数 {encode(data['arguments'])}。返回摘要 {encode(data.get('result', {}))}。")
        for finding in row["findings"]:
            lines.append(f"- 第 {finding['chapter']} 章第 {finding['paragraph']} 段"
                         f"「{finding['quote']}」{finding['reason']}。")
    return "\n".join(lines) + "\n"


def _save(output, report):
    report["budget_used_rmb"] = math.fsum(row["budget_used_rmb"] for row in report["results"])
    return {"results": _write_text_safe(output / "results.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n"),
            "report": _write_text_safe(output / "tool_trace_report.md", _markdown(report))}


def run(root, *, dry_run, max_budget, limit, prices=None):
    root = Path(root).resolve()
    configured = load_settings(root)
    with TemporaryDirectory(prefix="v3-history-review-") as temporary:
        store = Store(Path(temporary))
        settings = replace(configured, workspace_root=store.root, story_root=store.root / "短篇",
                           offline=dry_run or configured.offline)
        gateway = Gateway(store, settings)
        profile = _profile(gateway, configured, dry_run, prices)
        profiles = {role: dict(profile) for role in ("writer", "editor")}
        gateway.ledger = _BenchmarkLedger()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%fZ")
        output = root / "evaluation" / "v3_tool_runs" / stamp
        output.mkdir(parents=True, exist_ok=False)
        report = dict(mode="dry-run" if dry_run else "live", status="running", model=profile["model"],
                      sampling=chat_sampling_options(profile, "continuity_critic"), max_budget_rmb=max_budget,
                      selected_cases=limit, results=[])
        _save(output, report)
        try:
            for case in CASES[:limit]:
                remaining = max_budget - report["budget_used_rmb"]
                if remaining <= 0:
                    report["status"] = "budget_stopped"
                    break
                row = _run_case(store, gateway, case, remaining, dry_run, profiles, root)
                report["results"].append(row)
                if "预算硬上限" in (row["error"] or "") or row["budget_used_rmb"] > remaining:
                    report["status"] = "budget_stopped"
                    break
                _save(output, report)
            else:
                report["status"] = "completed"
        except KeyboardInterrupt:
            report["status"] = "interrupted"
            raise
        finally:
            paths = _save(output, report)
    return paths, report


def main(argv=None, *, root=ROOT):
    parser = argparse.ArgumentParser(description="仅输入待审章的历史证据工具调用验证")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="使用本地确定性模型替身")
    mode.add_argument("--live", action="store_true", help="使用项目编辑模型，可能计费")
    parser.add_argument("--limit", type=int, choices=range(1, len(CASES) + 1), default=len(CASES))
    parser.add_argument("--max-budget", type=_nonnegative, default=5., metavar="RMB")
    parser.add_argument("--input-price", type=_nonnegative, help="人民币元／百万输入 Token")
    parser.add_argument("--output-price", type=_nonnegative, help="人民币元／百万输出 Token")
    args = parser.parse_args(argv)
    if (args.input_price is None) != (args.output_price is None):
        parser.error("必须同时传入 --input-price 和 --output-price")
    prices = None if args.input_price is None else (args.input_price, args.output_price)
    try:
        paths, report = run(root, dry_run=args.dry_run, max_budget=args.max_budget, limit=args.limit, prices=prices)
    except ValueError as error:
        parser.error(str(error))
    print(f"mode={report['mode']} status={report['status']} cases={len(report['results'])}/{args.limit}")
    for row in report["results"]:
        tools = ",".join(item["payload"]["tool_name"] for item in row["trace"]["tool_calls"])
        print(f"case={row['case_id']} chapters={row['chapter_count']} target={row['target_chapter']} "
              f"tool_calls={row['tool_calls']} tools={tools} verified_finding={str(row['verified_finding']).lower()}")
    print(f"budget_rmb={report['budget_used_rmb']:.6f}/{report['max_budget_rmb']:.6f}")
    for kind, path in paths.items():
        print(f"{kind}={path}")
    return int(args.dry_run and report["status"] == "completed"
               and not all(row["verified_finding"] for row in report["results"]))


if __name__ == "__main__":
    raise SystemExit(main())
