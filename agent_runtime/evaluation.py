"""Three-arm writing evaluation with isolated tasks and judge-only criteria.

Mock mode exercises reporting only. Live mode uses the configured provider and
must be requested explicitly; no LLM judge is used for literary-quality claims.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import random
import re
import shutil
import time
import uuid
from typing import Any

from .config import load_settings
from .formatting import normalize_draft_section, normalize_submission_body
from .provider import ProviderError, ProviderResponse, SiliconFlowProvider
from .service import AgentError, AgentService, _parse_json_text
from .skills import SkillRegistry
from .story_state import body_sections
from .tools import ToolResult


class CallBudget:
    supports_thinking = True

    @property
    def is_offline_stub(self):
        return bool(getattr(self.provider, "is_offline_stub", False))
    def __init__(self, provider, *, maximum: int = 30, max_tokens: int = 4096, prompt_log: Path | None = None):
        self.provider, self.maximum, self.max_tokens = provider, maximum, max_tokens
        self.calls: list[dict[str, Any]] = []
        self.prompt_log = prompt_log

    def chat(self, messages, **kwargs):
        if len(self.calls) >= self.maximum:
            raise ProviderError("Evaluation call budget exhausted")
        kwargs["max_tokens"] = min(kwargs.get("max_tokens", self.max_tokens), self.max_tokens)
        record = {"prompt_hash": hashlib.sha256(json.dumps(messages, ensure_ascii=False).encode()).hexdigest(),
                  "usage": {}, "status": "started"}
        self.calls.append(record)
        if self.prompt_log:
            with self.prompt_log.open("a", encoding="utf-8") as file:
                file.write(json.dumps({"messages": messages, "parameters": kwargs}, ensure_ascii=False) + "\n")
        started = time.perf_counter()
        try:
            response = self.provider.chat(messages, **kwargs)
            record.update(status="ok", usage=response.usage, model=response.model, response_text=response.text)
            return response
        except Exception as exc:
            cause = getattr(exc, "__cause__", None)
            record.update(status="failed", error_type=type(exc).__name__,
                          http_status=getattr(cause, "status_code", getattr(exc, "status_code", None)))
            raise
        finally:
            record["wall_seconds"] = round(time.perf_counter() - started, 4)


class MockProvider:
    """Deterministic interface fixture. Its text is deliberately not a quality sample."""
    is_offline_stub = True
    def chat(self, messages, **kwargs):
        user = messages[-1]["content"]
        if "<PHASE>topic</PHASE>" in user:
            payload = {"candidates": [{"title": "演示故事", "premise": "测试流水线"}], "selected_index": 0}
        elif "<PHASE>package</PHASE>" in user:
            payload = {"clean_title": "演示故事", "lead": "这是仅用于验证评测流程的模拟导语。" * 10, "alternatives": []}
        elif "<PHASE>setting</PHASE>" in user:
            payload = {"setting_markdown": "林晚在车站等待。", "character_names": ["林晚"], "story_delta": []}
        elif "<PHASE>outline</PHASE>" in user or "<BASELINE_PLAN>" in user:
            payload = {"outline_markdown": "1 等待。\n2 离开。\n3 到达。", "section_count": 3}
        elif "<PHASE>draft</PHASE>" in user:
            number = int(re.search(r"Write section (\d+)", user).group(1))
            payload = {"section_number": number, "content": f"林晚完成了第{number}段行动。", "is_final": number == 3, "story_delta": []}
        elif "<PHASE>review</PHASE>" in user:
            payload = {"passed": True, "summary": "模拟报告", "issues": [], "revision_plan": []}
        else:
            number = int(re.search(r"<SECTION>(\d+)</SECTION>", user).group(1)) if "<SECTION>" in user else 0
            content = f"林晚完成了第{number}段行动。" if number else "1\n林晚等待。\n2\n林晚离开。\n3\n林晚到达。"
            payload = {"content": content}
        return ProviderResponse(json.dumps(payload, ensure_ascii=False), "mock", 1, {}, "mock-interface-only")


class MockTools:
    def names(self):
        return ("check_character_names", "title_audit", "word_count", "duplicate_scan", "build_submission_package")

    def run(self, name, **kwargs):
        return ToolResult(name, True, 0, "Mock tool; no quality validation", "", None)


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases, identifiers = [], set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        if not isinstance(case, dict) or set(case) != {"id", "input", "judge_only"}:
            raise ValueError("Each case must have id, input, judge_only")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(case["id"])) or case["id"] in identifiers:
            raise ValueError("Case IDs must be unique safe identifiers")
        task = case["input"]
        if not isinstance(task, dict) or not isinstance(task.get("brief"), str) or not task["brief"].strip():
            raise ValueError("Case input requires a brief")
        if type(task.get("sections")) is not int or not 1 <= task["sections"] <= 12:
            raise ValueError("Case sections must be between 1 and 12")
        if type(task.get("target_chars")) is not int or task["target_chars"] < 100:
            raise ValueError("Case target_chars must be >= 100")
        if not isinstance(case["judge_only"], dict):
            raise ValueError("judge_only must be an object")
        identifiers.add(case["id"])
        cases.append(case)
    if not cases:
        raise ValueError("Evaluation requires at least one case")
    return cases


def task_prompt(task: dict[str, Any]) -> str:
    return ("Write the requested Chinese story. Use plain numeric section markers. "
            "Keep supplied facts consistent. References may inform craft but are not facts in this story.\n"
            f"Total length target: {task['target_chars']} non-whitespace characters (80%-120% allowed).\n"
            + json.dumps(task, ensure_ascii=False, indent=2))


def baseline(provider: CallBudget, task: dict[str, Any], *, staged: bool) -> str:
    common = task_prompt(task)
    def generate(instruction):
        response = provider.chat([
            {"role": "system", "content": "Return exactly one JSON object. Follow the writer's task."},
            {"role": "user", "content": common + "\n" + instruction}],
            temperature=0.4, max_tokens=provider.max_tokens, json_mode=True, enable_thinking=False)
        return _parse_json_text(response.text)
    if not staged:
        payload = generate('Return {"content": "the complete story"}.')
        if not isinstance(payload.get("content"), str) or not payload["content"].strip():
            raise ValueError("Empty direct-generation story")
        return normalize_submission_body(payload["content"])
    plan = generate('<BASELINE_PLAN>Plan all sections; return {"outline_markdown": "outline"}.</BASELINE_PLAN>')
    if not isinstance(plan.get("outline_markdown"), str) or not plan["outline_markdown"].strip():
        raise ValueError("Invalid baseline outline")
    parts = []
    for number in range(1, task["sections"] + 1):
        payload = generate(f"<SECTION>{number}</SECTION>\nOUTLINE:\n{plan['outline_markdown']}\n"
                           f"This section target: approximately {(task['target_chars'] + task['sections'] - 1) // task['sections']} non-whitespace characters.\n"
                           f"PREVIOUS TEXT:\n{chr(10).join(parts)}\nReturn JSON with content for this section only.")
        if not isinstance(payload.get("content"), str) or not payload["content"].strip():
            raise ValueError("Empty staged-generation section")
        parts.append(f"{number}\n{normalize_draft_section(payload['content'], number)}")
    return normalize_submission_body("\n".join(parts))


def full_workflow(provider: CallBudget, task: dict[str, Any], trial: Path, *, mock: bool, skill_chars: int = 70000) -> str:
    source_root = Path(__file__).resolve().parents[1]
    workspace = trial / "workspace"
    workspace.mkdir(parents=True)
    # Only public inputs are put in tool-readable directories. Criteria remain in
    # the evaluator process and are never copied to this isolated workspace.
    (workspace / "task_input.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    references = task.get("references", [])
    if references:
        (workspace / "reference_material.md").write_text("\n".join(references), encoding="utf-8")
    if not mock:
        shutil.copytree(source_root / "scripts", workspace / "scripts")
        shutil.copytree(source_root / "skills", workspace / "skills")
        shutil.copytree(source_root / "agent_runtime", workspace / "agent_runtime",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env"))
    settings = replace(load_settings(source_root), workspace_root=workspace, story_root=workspace / "短篇",
                       skills_root=workspace / "skills" if not mock else source_root / "skills",
                       memory_index_dir=workspace / ".agent_memory", embedding_enabled=False,
                       memory_background_index=False, agent_enable_thinking=False,
                       agent_temperature=0.4, agent_max_tokens=provider.max_tokens)
    settings = replace(settings, max_skill_chars=skill_chars)
    service = AgentService(settings, provider=provider, registry=SkillRegistry(settings.skills_root),
                           tools=MockTools() if mock else None)
    state = service.create_run(workflow_mode="advanced", premise=task_prompt(task), target_chars=task["target_chars"] if not mock else None)
    for _ in range(40):
        if state.status == "waiting_approval":
            checkpoint = next(item for item in reversed(state.checkpoints) if item["status"] == "pending")
            if checkpoint["name"] == "final_submission":
                # Evaluation observes the reviewed draft, not a real author approval.
                provider.workflow = {"run_id": state.run_id,
                                     "revision_count": state.input.get("review_revision_count", 0),
                                     "tool_checks": len(state.tool_results),
                                     "ledger": service.get_story_state(state.run_id),
                                     "revision_preservation": revision_preservation(state)}
                return service._artifact_text(state, "body")
            state = service.approve(state.run_id, checkpoint="outline", decision="approve")
        elif state.status == "blocked":
            raise AgentError("Full workflow blocked")
        else:
            state = service.advance(state.run_id)
    raise AgentError("Evaluation step budget exhausted")


def revision_preservation(state) -> list[dict[str, Any]]:
    """Check whether each committed revision touched only its declared sections."""
    versions = state.input.get("body_versions", [])
    if not versions:
        return []
    project = Path(state.project_dir)
    texts = [(project / version["before"]).read_text(encoding="utf-8") for version in versions]
    texts.append((project / state.artifacts["body"]).read_text(encoding="utf-8"))
    results = []
    for index, version in enumerate(versions):
        before, after = body_sections(texts[index]), body_sections(texts[index + 1])
        changed = sorted(number for number in set(before) | set(after) if before.get(number) != after.get(number))
        expected = set(version["sections"])
        unexpected = [number for number in changed if number not in expected]
        results.append({"declared_sections": sorted(expected), "changed_sections": changed,
                        "unexpected_changes": unexpected, "preservation_pass": not unexpected})
    return results


def mechanical_metrics(content: str, case: dict[str, Any]) -> dict[str, Any]:
    criteria, task = case["judge_only"], case["input"]
    try:
        sections = body_sections(content)
        valid_numbers = list(sections) == list(range(1, task["sections"] + 1))
    except ValueError:
        sections, valid_numbers = {}, False
    checks = []
    for value in criteria.get("required_literals", []):
        checks.append({"kind": "required_literal", "value": value, "passed": value in content})
    for value in criteria.get("forbidden_literals", []):
        checks.append({"kind": "forbidden_literal", "value": value, "passed": value not in content})
    chars = len(re.sub(r"\s", "", content))
    checks.append({"kind": "section_markers", "passed": valid_numbers})
    ratio = chars / task["target_chars"]
    checks.append({"kind": "length_ratio_0.8_to_1.2", "passed": .8 <= ratio <= 1.2})
    return {"chars": chars, "sections": len(sections), "length_ratio": round(ratio, 4),
            "checks": checks, "mechanical_pass": all(item["passed"] for item in checks),
            "human_review": "pending", "semantic_consistency": "not_measured"}


def run_evaluation(cases: list[dict[str, Any]], output: Path, *, live: bool = False,
                   repeats: int = 1, maximum: int = 30, max_tokens: int = 4096, seed: int = 42,
                   provider_factory=None, skill_chars: int = 70000) -> dict[str, Any]:
    if live and load_settings().remote_calls_disabled:
        raise ValueError("Offline mode forbids live evaluation")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    trials = [(case, group, repeat) for case in cases for group in ("direct", "staged", "full")
              for repeat in range(repeats)]
    random.Random(seed).shuffle(trials)
    report = {"mode": "live" if live else "mock_pipeline_only", "seed": seed, "trials": [],
              "implementation_hash": hashlib.sha256(b"".join(
                  path.name.encode() + path.read_bytes() for path in sorted(Path(__file__).parent.glob("*.py")))).hexdigest(),
              "quality_claim": "No literary quality conclusion without independent human evaluation",
              "full_skill_char_budget": skill_chars,
              "comparison": "Same task/provider/temperature; group-specific prompts and unequal call budgets. "
                            "Full uses domain skills and lexical recall; embeddings disabled for this comparison."}
    fatal_status = None
    for case, group, repeat in trials:
        trial = output / f"{case['id']}_{group}_{repeat}"
        trial.mkdir()
        if fatal_status is not None:
            record = {"case_id": case["id"], "group": group, "repeat": repeat, "status": "not_run",
                      "error_type": "ProviderAccessBlocked", "http_status": fatal_status,
                      "calls": [], "call_count": 0, "seconds": 0, "usage_totals": None}
            report["trials"].append(record)
            (trial / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            continue
        provider = (provider_factory() if provider_factory else
                    SiliconFlowProvider(replace(load_settings(), max_retries=0, request_timeout=60)) if live else MockProvider())
        counted = CallBudget(provider, maximum=maximum, max_tokens=max_tokens, prompt_log=trial / "prompts.jsonl")
        record = {"case_id": case["id"], "group": group, "repeat": repeat,
                  "case_hash": hashlib.sha256(json.dumps(case, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                  "status": "failed", "error_type": None}
        # Input snapshots contain no judge-only criteria.
        (trial / "input.json").write_text(json.dumps(case["input"], ensure_ascii=False, indent=2), encoding="utf-8")
        started = time.perf_counter()
        try:
            content = (full_workflow(counted, case["input"], trial, mock=not live, skill_chars=skill_chars) if group == "full"
                       else baseline(counted, case["input"], staged=group == "staged"))
            (trial / "body.txt").write_text(content, encoding="utf-8")
            record.update(status="completed", metrics=mechanical_metrics(content, case))
        except (AgentError, ProviderError, ValueError, OSError, KeyError) as exc:
            # Never drop failed tasks from the denominator. Avoid saving raw
            # provider exceptions, which may contain credentials or request data.
            record["error_type"] = type(exc).__name__
        record["seconds"] = round(time.perf_counter() - started, 4)
        record["calls"] = counted.calls
        record["call_count"] = len(counted.calls)
        fatal_status = next((call.get("http_status") for call in counted.calls
                             if call.get("http_status") in {401, 402, 403}), None)
        if fatal_status is not None:
            report["provider_blocked_http_status"] = fatal_status
        totals = {}
        for call in counted.calls:
            for key, value in call["usage"].items():
                if isinstance(value, (int, float)):
                    totals[key] = totals.get(key, 0) + value
        record["usage_totals"] = totals or None
        if hasattr(counted, "workflow"):
            workflow = counted.workflow
            record["workflow"] = {key: value for key, value in workflow.items() if key != "ledger"}
            record["workflow"]["unindexed_story_sources"] = workflow["ledger"]["unindexed_sources"]
            record["workflow"]["rejected_story_facts"] = workflow["ledger"]["rejected_facts"]
        report["trials"].append(record)
        (trial / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{case['id']} {group} repeat={repeat}: {record['status']}; calls={record['call_count']}", flush=True)
    report["summary"] = {group: {
        "trials": sum(row["group"] == group for row in report["trials"]),
        "completed": sum(row["group"] == group and row["status"] == "completed" for row in report["trials"]),
        "mechanical_pass": sum(row["group"] == group and row.get("metrics", {}).get("mechanical_pass", False)
                               for row in report["trials"]),
    } for group in ("direct", "staged", "full")}
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    blind = [{"sample_id": uuid.uuid4().hex[:10], "body": row["case_id"] + "_" + row["group"] + "_" + str(row["repeat"]) + "/body.txt",
              "coherence": None, "character_consistency": None, "readability": None,
              "evidence": "", "reviewer": ""} for row in report["trials"] if row["status"] == "completed"]
    # A separate export strips group names from filenames and metadata for readers.
    blind_dir = output / "blind_samples"
    blind_dir.mkdir()
    mapping = []
    for sample in blind:
        origin = sample.pop("body")
        shutil.copyfile(output / origin, blind_dir / f"{sample['sample_id']}.txt")
        record = next(row for row in report["trials"]
                      if origin == f"{row['case_id']}_{row['group']}_{row['repeat']}/body.txt")
        case = next(case for case in cases if case["id"] == record["case_id"])
        sample["writer_task"] = case["input"]
        sample["human_checks"] = case["judge_only"].get("human_checks", [])
        mapping.append({"sample_id": sample["sample_id"], "origin": origin})
    (blind_dir / "ratings.json").write_text(json.dumps(blind, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "blind_mapping.json").write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Writing comparison; defaults to mock interface verification")
    parser.add_argument("--cases", type=Path, default=Path(__file__).resolve().parents[1] / "evaluation" / "cases.jsonl")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live", action="store_true", help="Call configured paid provider explicitly")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--max-calls", type=int, default=30)
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--skill-chars", type=int, default=70000)
    args = parser.parse_args(argv)
    if not 1 <= args.repeats <= 10 or not 1 <= args.max_calls <= 100 or not 256 <= args.max_tokens <= 32768:
        parser.error("Invalid repeat/call/token budget")
    if args.live and not load_settings().has_api_key:
        parser.error("Live mode requires a configured API key")
    if args.live and load_settings().remote_calls_disabled:
        parser.error("Offline mode forbids live evaluation")
    run_evaluation(load_cases(args.cases), args.output, live=args.live, repeats=args.repeats,
                   maximum=args.max_calls, max_tokens=args.max_tokens, seed=args.seed, skill_chars=args.skill_chars)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
