"""Paired continuity review with the existing tools and with chapter retrieval."""

import argparse
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_runtime.config import load_settings
from agent_runtime.v2.gateway import Gateway
from agent_runtime.v2.store import Store
from evaluation.v3_committee_benchmark import _BenchmarkLedger, _profile
from evaluation.v3_tool_calling_demo import CASES, _run_case


ROOT = Path(__file__).resolve().parents[1]
NORMAL_VARIANTS = (
    "截至上午交接结束，唯一的黄铜封签始终由林覃随身保管，期间无人转交。",
    "同一天下午十四点十五分，许梨仍在北岸灯房值守，南站柜台由同事代她签收。",
)


def review_cases():
    controls = [replace(case, id=case.id + "_control", expected_defect=False, current_quote=quote,
                        chapters=(*case.chapters[:-1], case.chapters[-1].replace(case.current_quote, quote)))
                for case, quote in zip(CASES, NORMAL_VARIANTS)]
    return (*CASES, *controls)


def summarize(rows):
    valid = [row for row in rows if row["status"] == "completed"]
    positives = [row for row in valid if row["expected_defect"]]
    negatives = [row for row in valid if not row["expected_defect"]]
    return dict(
        total=len(rows), valid=len(valid),
        verified_defects=sum(row["verified_finding"] for row in positives), positive_cases=len(positives),
        false_positives=sum(bool(row["findings"]) for row in negatives), negative_cases=len(negatives),
        input_tokens=sum(row["input_tokens"] for row in valid)
        if valid and all(row["input_tokens"] is not None for row in valid) else None,
    )


def run(dry_run, max_budget, prices=None):
    settings = load_settings(ROOT)
    cases = review_cases()
    arms = {}
    remaining = max_budget
    for hybrid in (False, True):
        name = "hybrid" if hybrid else "existing_tools"
        with TemporaryDirectory(prefix="chapter-rag-review-") as temporary:
            store = Store(Path(temporary))
            gateway = Gateway(store, replace(settings, workspace_root=store.root, offline=dry_run or settings.offline,
                                             chapter_local_bge=hybrid, chapter_rag_enabled=True))
            profile = _profile(gateway, settings, dry_run, prices)
            profiles = {role: dict(profile) for role in ("writer", "editor")}
            gateway.ledger = _BenchmarkLedger()
            rows = []
            for case in cases:
                if remaining <= 0:
                    break
                result = _run_case(store, gateway, case, remaining, dry_run, profiles, ROOT, hybrid=hybrid)
                rows.append(result)
                remaining -= result["budget_used_rmb"]
            arms[name] = dict(summary=summarize(rows), rows=rows)
    return dict(mode="fixture_transport" if dry_run else "live", model=profile["model"],
                cases_per_arm=len(cases), max_budget=max_budget, budget_used=max_budget - remaining, arms=arms)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--dry-run", action="store_true", help="Test tool/quote wiring with a scripted model")
    choice.add_argument("--live", action="store_true", help="Run the configured editor model on synthetic manuscripts")
    parser.add_argument("--max-budget", type=float, default=5.0, metavar="RMB")
    parser.add_argument("--input-price", type=float, help="RMB per million input tokens")
    parser.add_argument("--output-price", type=float, help="RMB per million output tokens")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if (args.input_price is None) != (args.output_price is None) or args.max_budget <= 0:
        parser.error("provide both prices or neither, and use a positive budget")
    prices = None if args.input_price is None else (args.input_price, args.output_price)
    if prices is not None and min(prices) < 0:
        parser.error("prices must be nonnegative")
    report = run(args.dry_run, args.max_budget, prices)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for arm, row in report["arms"].items():
        print(arm, row["summary"])


if __name__ == "__main__":
    main()
