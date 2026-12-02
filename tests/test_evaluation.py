import json
from pathlib import Path

import pytest

from agent_runtime.evaluation import (CallBudget, MockProvider, load_cases, mechanical_metrics,
                                      run_evaluation)
from agent_runtime.provider import ProviderError


def case():
    return {"id": "isolation", "input": {"brief": "写车站等待故事", "sections": 3, "target_chars": 1200},
            "judge_only": {"required_literals": ["JUDGE_ONLY_SENTINEL"], "human_checks": ["有没有矛盾"]}}


def test_all_three_groups_exclude_judge_only_and_export_blind_samples(tmp_path):
    class GuardedMock(MockProvider):
        def chat(self, messages, **kwargs):
            assert "JUDGE_ONLY_SENTINEL" not in json.dumps(messages)
            return super().chat(messages, **kwargs)
    report = run_evaluation([case()], tmp_path / "out", provider_factory=GuardedMock)
    assert report["mode"] == "mock_pipeline_only"
    assert len(report["trials"]) == 3
    assert all(row["status"] == "completed" for row in report["trials"])
    assert all(row["metrics"]["mechanical_pass"] is False for row in report["trials"])
    ratings = json.loads((tmp_path / "out" / "blind_samples" / "ratings.json").read_text(encoding="utf-8"))
    assert len(ratings) == 3
    assert all("group" not in item and item["coherence"] is None for item in ratings)
    workspace = next((tmp_path / "out").glob("*_full_*/workspace"))
    for source in workspace.rglob("*.json"):
        assert "JUDGE_ONLY_SENTINEL" not in source.read_text(encoding="utf-8")


def test_failed_trials_remain_in_denominator_and_budget_caps_calls(tmp_path):
    report = run_evaluation([case()], tmp_path / "out", maximum=1)
    assert report["summary"]["full"] == {"trials": 1, "completed": 0, "mechanical_pass": 0}
    assert report["summary"]["staged"]["completed"] == 0
    assert all(row["call_count"] <= 1 for row in report["trials"])


def test_case_loader_rejects_path_traversal_ids_and_duplicate_cases(tmp_path):
    invalid = case()
    invalid["id"] = "../escape"
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(ValueError, match="safe identifiers"):
        load_cases(path)
    path.write_text(json.dumps(case()) + "\n" + json.dumps(case()), encoding="utf-8")
    with pytest.raises(ValueError, match="unique"):
        load_cases(path)


def test_length_and_marker_checks_do_not_claim_semantic_quality():
    source = case()
    source["input"]["target_chars"] = 100
    source["judge_only"] = {}
    metrics = mechanical_metrics("1\n" + "字" * 30 + "\n2\n" + "字" * 30 + "\n3\n" + "字" * 30, source)
    assert metrics["mechanical_pass"]
    assert metrics["semantic_consistency"] == "not_measured"
    assert metrics["human_review"] == "pending"


def test_relative_output_path_runs_full_workflow(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    report = run_evaluation([case()], Path("relative_output"))
    assert report["summary"]["full"]["completed"] == 1


def test_provider_account_rejection_stops_remaining_trials(tmp_path):
    class Rejected:
        def chat(self, *args, **kwargs):
            cause = RuntimeError("rejected")
            cause.status_code = 402
            raise ProviderError("provider refused") from cause
    report = run_evaluation([case()], tmp_path / "out", provider_factory=Rejected)
    assert report["provider_blocked_http_status"] == 402
    assert sum(row["call_count"] for row in report["trials"]) == 1
    assert sum(row["status"] == "not_run" for row in report["trials"]) == 2
