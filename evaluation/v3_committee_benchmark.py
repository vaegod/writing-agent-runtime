"""Compare both V2 review strategies on the same labeled Chinese manuscripts."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, suppress
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from statistics import mean, median
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter, sleep
from urllib.parse import urlparse

from langgraph.checkpoint.sqlite import SqliteSaver

from agent_runtime.config import load_settings
from agent_runtime.v2.budget import BudgetLedger
from agent_runtime.v2.control import chars
from agent_runtime.v2.editorial_evaluation import read_cases
from agent_runtime.v2.efficiency import cost_breakdown
from agent_runtime.v2.engine import Engine
from agent_runtime.v2.gateway import Gateway, snapshot
from agent_runtime.v2.model_transport import chat_sampling_options
from agent_runtime.v2.primitives import encode
from agent_runtime.v2.quality import evidence_span, normalize_issue
from agent_runtime.v2.review_committee import COMMITTEE_VERSION, ROLES
from agent_runtime.v2.review_repair_evaluation import call_records, chinese_cases
from agent_runtime.v2.runtime_helpers import paragraphs
from agent_runtime.v2.store import Store
from agent_runtime.v2.worker import tick


ROOT = Path(__file__).resolve().parents[1]
SUITES = {
    "consistency": ("v2_story_consistency.jsonl", read_cases),
    "review_repair": ("v2_review_repair.json", chinese_cases),
    "holdout": ("v2_revision_holdout.json", chinese_cases),
}
MODES = ("single", "committee")
DIAGNOSTIC_CATEGORIES = {"因果", "重复", "视角"}
INACTIVE_ISSUES = {"invalid", "retained", "dismissed", "resolved"}
DEFAULT_MAX_BUDGET = 5.0


def load_cases(root, suite, limit=None):
    cases, sources = [], {}
    for name in SUITES if suite == "all" else (suite,):
        filename, loader = SUITES[name]
        path = root / "evaluation" / "fixtures" / filename
        rows = loader(path)
        sources[name] = dict(file=path.relative_to(root).as_posix(), variants=len(rows),
                             sha256=sha256(path.read_bytes()).hexdigest())
        pairs = {}
        for row in rows:
            pairs.setdefault(row["pair"], []).append(row)
        for pair in pairs.values():
            for row in sorted(pair, key=lambda item: item["judge_only"]["expected_problem"]):
                cases.append(dict(row, suite=name))
    return cases[:limit], sources


def _anchor(revision, row):
    chapter, quote = row.get("chapter"), row.get("quote")
    number = row.get("paragraph", row.get("quote_paragraph"))
    if type(chapter) is not int or type(number) is not int or not isinstance(quote, str) or not quote.strip():
        return None
    end = row.get("paragraph_end", number + len(quote.splitlines()) - 1)
    span = evidence_span(revision, chapter, quote, number, end)
    if span and (span["start"], span["end"], span["quote"]) == (number, end, quote):
        return dict(chapter=chapter, paragraph=number, paragraph_end=end, quote=quote)
    return None


def _gold_evidence(case):
    for item in case["judge_only"]["evidence"]:
        # Consistency declares the chapter; the repair sets supply literal strings.
        quote = item["quote"] if isinstance(item, dict) else item
        for chapter in case["input"]["chapters"]:
            if isinstance(item, dict) and chapter["number"] != item["chapter"]:
                continue
            for number, source in enumerate(paragraphs(chapter["text"]), 1):
                if quote in source:
                    yield dict(chapter=chapter["number"], paragraph=number, quote=quote)


def score_issues(case, issues):
    revision, label = case["input"], case["judge_only"]
    categories = label.get("categories", [label["category"]])
    golden = list(_gold_evidence(case))
    diagnostic, matched = set(), False
    for raw in issues:
        if raw.get("status") in INACTIVE_ISSUES or raw.get("advisory"):
            continue
        issue = normalize_issue(raw)
        main = _anchor(revision, issue)
        category = issue.get("category")
        if main is None or category not in DIAGNOSTIC_CATEGORIES:
            continue
        diagnostic.add(category)
        if category not in categories:
            continue
        refs = [main, *(_anchor(revision, row) for row in issue.get("related_evidence", []))]
        matched |= any(ref and ref["chapter"] == expected["chapter"]
                       and ref["paragraph"] <= expected["paragraph"] <= ref["paragraph_end"]
                       and (expected["quote"] in ref["quote"] or ref["quote"] in expected["quote"])
                       for ref in refs for expected in golden)
    return dict(defect_detected=matched if label["expected_problem"] else None,
                clean_alert=bool(diagnostic) if not label["expected_problem"] else None,
                diagnostic_categories=sorted(diagnostic))


def _fake_transport(case, mode):
    """Exercise the difference branches with synthetic decisions."""
    label = case["judge_only"]
    defect_type, critic_category = {
        "因果": ("contradiction", "continuity"), "视角": ("pov_leak", "pov"),
        "重复": ("replayed_event", "repetition"),
    }[label["category"]]
    evidence = list(_gold_evidence(case))
    mock_miss = (mode, case["id"]) in {
        ("single", "medical_boundary_problem"), ("committee", "zh-evening_bus-1"),
    }
    tool_case = case["id"] == "remembered_scene_normal"
    mock_false_positive = mode == "committee" and tool_case
    if mock_false_positive:
        chapter = case["input"]["chapters"][0]
        evidence = [dict(chapter=chapter["number"], paragraph=1, quote=paragraphs(chapter["text"])[0])]
    shown = evidence if (label["expected_problem"] and not mock_miss) or mock_false_positive else []
    primary, related = (shown[0], shown[1:]) if shown else (None, [])

    def ref(row):
        return dict(chapter=row["chapter"], paragraph_anchor=row["paragraph"], quote=row["quote"])

    def respond(profile, messages, output, json_mode, task):
        if task == "review":
            issues = [dict(primary, category=label["category"], defect_type=defect_type,
                           reason="基准假响应中的情节疑点", suggestion="核对当前原文",
                           certainty="uncertain", protected=False, related_evidence=related)] if primary else []
            data = dict(issues=issues, chapter_checks=[])
        elif task == "continuity_critic":
            findings = [dict(ref(primary), critic_role=task, category=critic_category,
                             severity="high" if mock_false_positive else "medium",
                             issue_summary="基准假响应中的情节疑点", evidence_refs=[ref(r) for r in related],
                             suggested_action="preserve" if mock_false_positive else "manual_review")] if primary else []
            transcript = json.loads(messages[-1]["content"])["对话"]
            if tool_case and not any(row["role"] == "tool" for row in transcript):
                data = dict(content="", tool_calls=[dict(
                    name="get_chapter_excerpt", args=dict(chapter=1, max_chars=80),
                )])
            else:
                data = dict(content=encode(dict(findings=findings)), tool_calls=[])
        elif task == "editorial_critic" and tool_case:
            data = dict(findings=[dict(ref(primary), critic_role=task, category="pacing", severity="high",
                issue_summary="冲突裁决回归", evidence_refs=[], suggested_action="delete"),
                dict(critic_role=task, category="pacing", severity="low",
                chapter=1, paragraph_anchor=999, quote="用于离线验收的无效原文引文", issue_summary="锚点过滤回归",
                evidence_refs=[], suggested_action="manual_review")])
        elif task in {"editorial_critic", "compliance_critic"}:
            data = dict(findings=[])
        elif task == "pov_review":
            data = dict(issues=[], chapter_checks=[])
        else:
            raise AssertionError(f"unexpected dry-run model task: {task}")
        text = encode(data)
        input_tokens = max(1, sum(len(message["content"].encode("utf-8")) for message in messages) // 4)
        output_tokens = max(1, len(text.encode("utf-8")) // 4)
        return dict(text=text, finish_reason="stop", served_model=profile["model"],
                    usage=dict(prompt_tokens=input_tokens, completion_tokens=output_tokens,
                               total_tokens=input_tokens + output_tokens))

    return respond


def _seed_job(store, settings, public, mode, snap, remaining):
    chapters = public["chapters"]
    plan = [dict(number=chapter["number"], goal="审查此章公开文本", target_chars=chars(chapter["text"]))
            for chapter in chapters]
    book = store.create_book("中文审稿基准样本", dict(
        premise=public.get("setting") or "审查当前提供的独立中文稿件片段。",
        constraints="只审查当前公开原文。按证据报告情节、时间、人物知情与场景连续性相关问题。",
        chapter_count=len(chapters), target_chars=sum(row["target_chars"] for row in plan),
        pov="第一人称",
    ))
    with store.tx() as db:
        book = store.get("books", book["id"], db)
        # Fixtures have no authored outline or acceptance contract.
        book["plan"] = dict(chapters=plan)
        store.revision(db, book, chapters, complete=True)
    budget = dict(base_calls=min(8, settings.run_max_calls), hard_calls=settings.run_max_calls,
                  base_tokens=min(100000, settings.run_max_tokens), hard_tokens=settings.run_max_tokens,
                  hard_cost=remaining)
    return store.create_job(book["id"], book["version"], "review", "", budget, "benchmark-" + book["id"],
                            snap, review_mode=mode)


def _primary_anchors(case, gateway, records, committee):
    if committee is not None:
        candidates = sum(row["findings_count"] for row in committee["roles"].values())
        return candidates - committee["dropped_unanchored_count"], candidates
    for row in reversed(records):
        if row["task"] != "review" or row["status"] != "done":
            continue
        reply = row.get("response") or {}
        if not reply.get("finish_reason"):
            continue
        try:
            data, _ = gateway.contracts.parse(reply, "review", {})
        except (ValueError, TypeError):
            continue
        issues = [issue for issue in data["issues"] if issue.get("target", "body") == "body"]
        return sum(_anchor(case["input"], issue) is not None for issue in issues), len(issues)
    return 0, 0


def _reported_usage(usage):
    return all(type(usage.get(key)) is int and usage[key] >= 0
               for key in ("prompt_tokens", "completion_tokens", "total_tokens"))


class _BenchmarkLedger(BudgetLedger):
    def settle(self, budget, reservation, usage):
        # Split usage is required to settle a money cap based on distinct prices.
        super().settle(budget, reservation, usage if _reported_usage(usage) else {})


def _usage(records, profiles):
    calls = [dict(status=row["status"], role=row["role"], usage=(row.get("response") or {}).get("usage") or {})
             for row in records]
    priced = [row for row in calls if row["status"] == "done" and _reported_usage(row["usage"])]
    known = bool(priced) or not calls
    return dict(requests=len(records), usage_calls=len(priced),
                input_tokens=sum(row["usage"]["prompt_tokens"] for row in priced) if known else None,
                output_tokens=sum(row["usage"]["completion_tokens"] for row in priced) if known else None,
                estimated_cost_rmb=cost_breakdown(priced, profiles)["usage_priced_rmb"] if known else None)


def run_case(gateway, engine, case, mode, snap, remaining, dry_run):
    store = gateway.store
    gateway.transport = _fake_transport(case, mode) if dry_run else None
    job = _seed_job(store, gateway.settings, case["input"], mode, snap, remaining)
    started = perf_counter()
    for _ in range(4):
        tick(store, engine)
        job = store.get("jobs", job["id"])
        if job["status"] not in {"queued", "running"}:
            break
    elapsed = perf_counter() - started
    records = call_records(store, job["id"])
    report = job.get("quality_report") or {}
    committee = report.get("committee")
    if mode == "committee" and committee is None:
        committee = next((row for row in reversed(store.events(job["id"])) if row["kind"] == "review_committee"), None)
    valid = (job["status"] == "completed" and report.get("revision") == job["revision"]
             and (mode == "single" or bool(committee and committee["complete"])))
    issues = job.get("issues", [])
    anchors, candidates = _primary_anchors(case, gateway, records, committee)
    usage = _usage(records, snap["profiles"])
    spent = job["budget"]["cost"]
    reserved = max(0.0, spent - (usage["estimated_cost_rmb"] or 0.0))
    judgment = score_issues(case, issues) if valid else dict(
        defect_detected=None, clean_alert=None, diagnostic_categories=[],
    )
    return dict(mode=mode, suite=case["suite"], case_id=case["id"], pair=case["pair"], split=case["split"],
                category=case["judge_only"]["category"], expected_problem=case["judge_only"]["expected_problem"],
                valid_response=valid, state=job["status"], error=job.get("error"), elapsed_seconds=elapsed,
                anchor_valid=anchors, anchor_total=candidates, issues=issues, committee=committee,
                reserved_cost_rmb=reserved, budget_used_rmb=spent, **usage, **judgment)


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _reported_total(rows, key):
    values = [row[key] for row in rows if row[key] is not None]
    return sum(values) if values else None


def summarize(rows):
    valid = [row for row in rows if row["valid_response"]]
    problems = [row for row in valid if row["expected_problem"]]
    normals = [row for row in valid if not row["expected_problem"]]
    times = sorted(row["elapsed_seconds"] for row in rows)
    anchors = sum(row["anchor_valid"] for row in rows)
    candidates = sum(row["anchor_total"] for row in rows)
    hits = sum(row["defect_detected"] for row in problems)
    alerts = sum(row["clean_alert"] for row in normals)
    return dict(attempted=len(rows), valid=len(valid), valid_response_rate=_ratio(len(valid), len(rows)),
                problem_cases=len(problems), defect_hits=hits, defect_recall=_ratio(hits, len(problems)),
                clean_cases=len(normals), false_positives=alerts, clean_false_positive_rate=_ratio(alerts, len(normals)),
                valid_anchors=anchors, anchor_candidates=candidates, anchor_hit_rate=_ratio(anchors, candidates),
                mean_seconds=mean(times) if times else None, p50_seconds=median(times) if times else None,
                p95_seconds=times[math.ceil(.95 * len(times)) - 1] if times else None,
                requests=sum(row["requests"] for row in rows), usage_calls=sum(row["usage_calls"] for row in rows),
                input_tokens=_reported_total(rows, "input_tokens"), output_tokens=_reported_total(rows, "output_tokens"),
                estimated_cost_rmb=_reported_total(rows, "estimated_cost_rmb"),
                reserved_cost_rmb=sum(row["reserved_cost_rmb"] for row in rows))


def summarize_committee(rows):
    committees = [row["committee"] for row in rows if row["committee"]]
    by_role = {}
    for role in ROLES:
        stats = [record["roles"][role] for record in committees if role in record["roles"]]
        times = sorted(row["elapsed_ms"] / 1000 for row in stats)
        by_role[role] = dict(samples=len(stats), findings=sum(row["findings_count"] for row in stats),
            input_tokens=_reported_total(stats, "input_tokens"), output_tokens=_reported_total(stats, "output_tokens"),
            usage_calls=sum(row["usage_calls"] for row in stats), ledger_calls=sum(row["ledger_calls"] for row in stats),
            mean_tool_calls=_ratio(sum(row["tool_calls"] for row in stats), len(stats)),
            mean_seconds=mean(times) if times else None, p50_seconds=median(times) if times else None,
            p95_seconds=times[math.ceil(.95 * len(times)) - 1] if times else None)
    supplements = [row["pov_supplement"] for row in committees if "pov_supplement" in row]
    pov = dict(samples=len(supplements), primary_batches=sum(row["primary_batches"] for row in supplements),
               source_rechecks=sum(row["source_rechecks"] for row in supplements),
               mean_seconds=mean(row["elapsed_ms"] for row in supplements) / 1000 if supplements else None)
    return dict(roles=by_role, pov_supplement=pov,
                dropped_unanchored_count=sum(row["dropped_unanchored_count"] for row in committees),
                conflict_resolutions=sum(len(row["conflict_resolutions"]) for row in committees))


def compare_cases(rows):
    cases = {}
    for row in rows:
        cases.setdefault((row["suite"], row["case_id"]), {})[row["mode"]] = row
    differences = dict(v3_recovers=[], v3_new_false_positives=[], v3_misses=[])
    paired_valid = 0
    for (suite, case_id), results in cases.items():
        if set(results) != set(MODES) or not all(row["valid_response"] for row in results.values()):
            continue
        paired_valid += 1
        v2, v3 = (results[mode] for mode in MODES)
        detail = dict(suite=suite, case_id=case_id, category=v2["category"],
                      single_categories=v2["diagnostic_categories"], committee_categories=v3["diagnostic_categories"])
        if v2["expected_problem"]:
            if not v2["defect_detected"] and v3["defect_detected"]:
                differences["v3_recovers"].append(detail)
            elif v2["defect_detected"] and not v3["defect_detected"]:
                differences["v3_misses"].append(detail)
        elif not v2["clean_alert"] and v3["clean_alert"]:
            differences["v3_new_false_positives"].append(detail)
    return paired_valid, differences


def _display(value, fmt="{}"):
    return "—" if value is None else fmt.format(value)


def _markdown(report):
    a, b = (report["summary"][mode] for mode in MODES)
    sampling = (f"推理档位 {report['reasoning_effort']}" if report.get("reasoning_effort")
                else f"审稿温度 {report['temperature']}")
    lines = [f"# V2 Single 与 {COMMITTEE_VERSION} Committee 审稿对照", "",
        f"模式为 **{report['mode']}**，评测集为 **{report['suite']}**，状态为 **{report['status']}**。",
        f"计划 {report['selected_variants']} 个变体，两臂均有效的配对变体 {report['paired_valid_variants']} 个。",
        f"两臂模型为 {report['model']}，{sampling}。",
        f"累计估算预算 {report['max_budget_rmb']:.6f} 元，已计入预算 {report['budget_used_rmb']:.6f} 元。"]
    if report["mode"] == "dry-run":
        lines.append("离线假响应的命中、用量和耗时仅用于验证统计及流程。")
    if report["stop_reason"]:
        lines.append(f"运行因 {report['stop_reason']} 停止，已完成结果保留。")
    lines.extend(["", "## 总体对照", "", f"| 指标 | V2 Single | {COMMITTEE_VERSION} Committee |", "| --- | ---: | ---: |"])
    metrics = [
        ("尝试样本", "attempted", "{}"), ("有效响应率", "valid_response_rate", "{:.1%}"),
        ("缺陷召回率", "defect_recall", "{:.1%}"), ("正常稿误报率", "clean_false_positive_rate", "{:.1%}"),
        ("原始正文锚点有效率", "anchor_hit_rate", "{:.1%}"), ("Mean 秒", "mean_seconds", "{:.3f}"),
        ("P50 秒", "p50_seconds", "{:.3f}"), ("P95 秒", "p95_seconds", "{:.3f}"),
        ("输入 Token", "input_tokens", "{:,}"), ("输出 Token", "output_tokens", "{:,}"),
        ("已报告用量估算费用（元）", "estimated_cost_rmb", "{:.6f}"),
        ("未结算预留（元）", "reserved_cost_rmb", "{:.6f}"),
    ]
    lines.extend(f"| {label} | {_display(a[key], fmt)} | {_display(b[key], fmt)} |" for label, key, fmt in metrics)
    lines.append(f"| 已报告用量的请求 / 账本请求 | {a['usage_calls']} / {a['requests']} | "
                 f"{b['usage_calls']} / {b['requests']} |")
    lines.extend(["",
        "有效响应率的分母为已尝试的样本。召回率与误报率分别以有效问题稿和有效正常稿为分母。",
        "缺陷命中要求类别匹配且主引文或证据与金标在同一章段重叠。误报只统计有原文锚点的视角、因果和重复告警。",
        "锚点率以主审原始正文意见为分母，委员会计入仲裁前各角色报出的意见。耗时覆盖已尝试样本的运行阶段，P95 取最近秩。Token 和费用汇总已报告用量。",
        "两臂均运行只读审稿任务及 V2 视角补核。语料提供片段与部分设定，整稿验收和实际改稿不在评分范围内。",
        "", "## 委员会观测", "",
        "| 角色 | 检出 | 输入 Token | 输出 Token | 用量记录 | 平均工具调用 | Mean 秒 | P50 秒 | P95 秒 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for role, row in report["committee"]["roles"].items():
        lines.append(f"| {role} | {row['findings']} | {_display(row['input_tokens'])} | "
                     f"{_display(row['output_tokens'])} | {row['usage_calls']} / {row['ledger_calls']} | "
                     f"{_display(row['mean_tool_calls'], '{:.2f}')} | "
                     f"{_display(row['mean_seconds'], '{:.3f}')} | {_display(row['p50_seconds'], '{:.3f}')} | "
                     f"{_display(row['p95_seconds'], '{:.3f}')} |")
    committee = report["committee"]
    pov = committee["pov_supplement"]
    if pov["samples"]:
        lines.extend(["", f"视角补核共 **{pov['primary_batches']}** 个首轮批次、"
                      f"**{pov['source_rechecks']}** 次来源复核，阶段平均 **{pov['mean_seconds']:.3f} 秒**。"])
    lines.extend(["", f"幻觉锚点过滤 **{committee['dropped_unanchored_count']}** 条，"
                  f"跨角色冲突裁决 **{committee['conflict_resolutions']}** 次。", "", "## 逐样本差异"])
    for key, label in (
        ("v3_recovers", f"V2 漏检但 {COMMITTEE_VERSION} 检出"),
        ("v3_new_false_positives", f"V2 正常但 {COMMITTEE_VERSION} 新增误报"),
        ("v3_misses", f"V2 检出但 {COMMITTEE_VERSION} 漏检"),
    ):
        rows = report["differences"][key]
        lines.extend(["", f"### {label}（{len(rows)}）", ""])
        if rows:
            lines.extend(["| 评测集 | Case ID | 缺陷类别 |", "| --- | --- | --- |"])
            lines.extend(f"| {row['suite']} | {row['case_id']} | {row['category']} |" for row in rows)
        else:
            lines.append("本次无此类差异。")
    return "\n".join(lines) + "\n"


def _write_text_safe(target: Path, content: str) -> Path:
    """Publish a complete report, retaining the snapshot if the target is locked."""
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                            prefix=target.name + ".", suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(content)
        handle.flush()

    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            os.replace(temporary, target)
            return target
        except PermissionError:
            if delay is None:
                break
            sleep(delay)

    try:
        with target.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
    except PermissionError:
        # A lock denying both rename and write must leave a readable checkpoint.
        return temporary
    with suppress(OSError):
        temporary.unlink(missing_ok=True)
    return target


def _save(output, report):
    rows = report["results"]
    report["summary"] = {mode: summarize([row for row in rows if row["mode"] == mode]) for mode in MODES}
    report["committee"] = summarize_committee(rows)
    report["paired_valid_variants"], report["differences"] = compare_cases(rows)
    report["budget_used_rmb"] = math.fsum(row["budget_used_rmb"] for row in rows)
    return {
        name: _write_text_safe(output / name, text)
        for name, text in (("results.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n"),
                           ("comparison_report.md", _markdown(report)))
    }


def _profile(gateway, settings, dry_run, prices):
    profile = gateway.defaults()["editor"]
    if dry_run:
        return dict(profile, model="dry-run-fixture-model", base_url="https://benchmark.invalid/v1",
                    input_price=1.0, output_price=2.0)
    if settings.remote_calls_disabled:
        raise ValueError("当前配置禁用了真实模型调用")
    if not settings.has_api_key:
        raise ValueError("请先配置 OPENAI_COMPATIBLE_API_KEY")
    if prices is not None:
        return dict(profile, input_price=prices[0], output_price=prices[1])
    host = urlparse(profile["base_url"]).hostname or ""
    if (not (host == "siliconflow.cn" or host.endswith(".siliconflow.cn"))
            or profile["input_price"] is None or profile["output_price"] is None):
        raise ValueError("当前供应商或模型无可用估价，请同时提供 --input-price 和 --output-price")
    return profile


def run(root, *, suite, dry_run, limit=None, max_budget=DEFAULT_MAX_BUDGET, prices=None):
    root = Path(root).resolve()
    cases, sources = load_cases(root, suite, limit)
    settings = load_settings(root)
    with TemporaryDirectory(prefix="v3-review-ab-") as temporary, ExitStack() as cleanup:
        arms = {}
        for mode in MODES:
            arm_root = Path(temporary) / mode
            arm_root.mkdir()
            store = Store(arm_root)
            gateway = Gateway(store, replace(settings, workspace_root=arm_root,
                                             story_root=arm_root / "短篇", offline=dry_run or settings.offline))
            gateway.ledger = _BenchmarkLedger()
            saver = cleanup.enter_context(SqliteSaver.from_conn_string(str(store.folder / "checkpoints.sqlite3")))
            arms[mode] = (gateway, Engine(store, gateway, saver))
        profile = _profile(arms["single"][0], settings, dry_run, prices)
        sampling = chat_sampling_options(profile, "review")
        snap = snapshot(root, {role: dict(profile) for role in ("writer", "editor")})
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%fZ")
        output = root / "evaluation" / "v3_runs" / stamp
        output.mkdir(parents=True, exist_ok=False)
        report = dict(mode="dry-run" if dry_run else "live", suite=suite, status="running",
                      committee_version=COMMITTEE_VERSION,
                      stop_reason=None, sources=sources, limit=limit, selected_variants=len(cases),
                      model=profile["model"], temperature=sampling.get("temperature"),
                      reasoning_effort=sampling.get("reasoning_effort"),
                      service_tier=sampling.get("service_tier"), max_budget_rmb=max_budget,
                      prices_rmb_per_million=dict(input=profile["input_price"], output=profile["output_price"]),
                      results=[])
        _save(output, report)
        try:
            # Alternate arm order. Both arms spend from one cumulative cap.
            for index, case in enumerate(cases):
                for mode in MODES if index % 2 == 0 else reversed(MODES):
                    remaining = max_budget - report["budget_used_rmb"]
                    if remaining <= 0:
                        report.update(status="budget_stopped", stop_reason="max_budget")
                        break
                    row = run_case(*arms[mode], case, mode, snap, remaining, dry_run)
                    report["results"].append(row)
                    if "预算硬上限" in (row["error"] or "") or row["budget_used_rmb"] > remaining:
                        report.update(status="budget_stopped", stop_reason="max_budget_or_runtime_cap")
                    _save(output, report)
                    if report["status"] == "budget_stopped":
                        break
                if report["status"] == "budget_stopped":
                    break
            else:
                report["status"] = "completed"
        except KeyboardInterrupt:
            report.update(status="interrupted", stop_reason="keyboard_interrupt")
            raise
        finally:
            saved = _save(output, report)
        if any(path.name != name for name, path in saved.items()):
            report["fallback_files"] = {name: path.name for name, path in saved.items() if path.name != name}
    return output, report


def _nonnegative(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("必须为有限非负数")
    return number


def main(argv=None, *, root=ROOT):
    parser = argparse.ArgumentParser(description="同模型、同温度的 V2/V3 中文稿件审查 A/B 评测")
    execution = parser.add_mutually_exclusive_group(required=True)
    execution.add_argument("--dry-run", action="store_true", help="用确定性假响应全离线验证")
    execution.add_argument("--live", action="store_true", help="使用项目配置的编辑模型，可能计费")
    parser.add_argument("--suite", choices=[*SUITES, "all"], default="all")
    parser.add_argument("--limit", type=int, help="按正常稿、问题稿的配对顺序截取前 N 个变体")
    parser.add_argument("--max-budget", type=_nonnegative, default=DEFAULT_MAX_BUDGET, metavar="RMB",
                        help="两臂累计估算费用硬上限（元，默认 %(default)s）")
    parser.add_argument("--input-price", type=_nonnegative, help="覆盖输入人民币单价（元／百万 Token）")
    parser.add_argument("--output-price", type=_nonnegative, help="覆盖输出人民币单价（元／百万 Token）")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit 必须为正整数")
    if (args.input_price is None) != (args.output_price is None):
        parser.error("必须同时传入 --input-price 和 --output-price")
    prices = None if args.input_price is None else (args.input_price, args.output_price)
    try:
        output, report = run(root, suite=args.suite, dry_run=args.dry_run, limit=args.limit,
                             max_budget=args.max_budget, prices=prices)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"mode={report['mode']} suite={report['suite']} status={report['status']} "
          f"variants={report['selected_variants']} paired_valid={report['paired_valid_variants']}")
    for mode, row in report["summary"].items():
        print(f"{mode}: attempts={row['attempted']} valid={row['valid']} "
              f"recall={_display(row['defect_recall'], '{:.1%}')} "
              f"clean_fpr={_display(row['clean_false_positive_rate'], '{:.1%}')} "
              f"calls={row['requests']}")
    committee = report["committee"]
    print(f"committee: dropped_unanchored={committee['dropped_unanchored_count']} "
          f"conflicts={committee['conflict_resolutions']}")
    print(f"budget_rmb={report['budget_used_rmb']:.6f}/{report['max_budget_rmb']:.6f}")
    fallback = report.get("fallback_files", {})
    print(f"results={output / fallback.get('results.json', 'results.json')}")
    print(f"report={output / fallback.get('comparison_report.md', 'comparison_report.md')}")
    return int(report["mode"] == "dry-run" and report["status"] == "completed"
               and report["paired_valid_variants"] != report["selected_variants"])


if __name__ == "__main__":
    raise SystemExit(main())
