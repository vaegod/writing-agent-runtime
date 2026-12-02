from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import shutil
from statistics import median
from threading import Lock
from types import SimpleNamespace

import openai
import pytest

from agent_runtime.v2.model_transport import REVIEW_TEMPERATURE
from evaluation import v3_committee_benchmark as benchmark


@pytest.fixture
def bench_root(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1]
    for directory in ("skills", "evaluation/fixtures"):
        shutil.copytree(source / directory, tmp_path / directory)
    for name in ("本机规则.md", "投稿指南_腾讯文档_清洗版.md"):
        shutil.copyfile(source / name, tmp_path / name)
    monkeypatch.setenv("AGENT_RUN_MAX_CALLS", "80")
    monkeypatch.setenv("AGENT_RUN_MAX_TOKENS", "2000000")
    return tmp_path


def read_output(root):
    output, = (root / "evaluation/v3_runs").iterdir()
    assert {p.name for p in output.iterdir()} == {"results.json", "comparison_report.md"}
    return json.loads((output / "results.json").read_text(encoding="utf-8")), (
        output / "comparison_report.md").read_text(encoding="utf-8")


def test_report_publish_retries_transient_windows_permission_errors(tmp_path, monkeypatch):
    target = tmp_path / "comparison_report.md"
    content = "# 完整报告\n\n重试后的 UTF-8 内容。\n"
    target.write_text("上一个快照\n", encoding="utf-8")
    real_replace = benchmark.os.replace
    attempts, delays = [], []

    def replace_after_unlock(source, destination):
        attempts.append(source)
        assert source.parent == target.parent and source.suffix == ".tmp"
        assert source.read_text(encoding="utf-8") == content
        if len(attempts) <= 2:
            raise PermissionError(5, "sharing violation")
        real_replace(source, destination)

    monkeypatch.setattr(benchmark.os, "replace", replace_after_unlock)
    monkeypatch.setattr(benchmark, "sleep", delays.append)
    assert benchmark._write_text_safe(target, content) == target
    assert target.read_text(encoding="utf-8") == content
    assert len(attempts) == 3 and delays == [0.05, 0.1]
    assert list(tmp_path.iterdir()) == [target]


def test_report_publish_falls_back_after_windows_replace_retries(tmp_path, monkeypatch):
    target = tmp_path / "results.json"
    content = '{"状态":"完整","样本":36}\n'
    target.write_text('{"状态":"上一版"}\n', encoding="utf-8")
    attempts, delays = [], []

    def locked_replace(source, destination):
        attempts.append(source)
        assert destination == target
        raise PermissionError(5, "replace denied")

    monkeypatch.setattr(benchmark.os, "replace", locked_replace)
    monkeypatch.setattr(benchmark, "sleep", delays.append)
    assert benchmark._write_text_safe(target, content) == target
    assert target.read_text(encoding="utf-8") == content
    assert len(attempts) == 6 and delays == [0.05, 0.1, 0.2, 0.4, 0.8]
    assert list(tmp_path.iterdir()) == [target]

    original_open = Path.open

    def deny_target_write(path, mode="r", *args, **kwargs):
        if path == target and mode == "w":
            raise PermissionError(5, "write denied")
        return original_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(Path, "open", deny_target_write)
        checkpoint = benchmark._write_text_safe(target, '{"状态":"保留快照"}\n')
    assert checkpoint != target and checkpoint.suffix == ".tmp"
    assert checkpoint.read_text(encoding="utf-8") == '{"状态":"保留快照"}\n'
    assert target.read_text(encoding="utf-8") == content


def test_dry_run_all_drives_72_review_jobs_and_exports_both_reports(bench_root, capsys):
    fixtures = {p.relative_to(bench_root).as_posix(): sha256(p.read_bytes()).hexdigest()
                for p in (bench_root / "evaluation/fixtures").iterdir()}
    assert benchmark.main(["--suite", "all", "--dry-run"], root=bench_root) == 0
    stdout = capsys.readouterr().out
    assert "variants=36 paired_valid=36" in stdout
    report, markdown = read_output(bench_root)
    rows = report["results"]
    assert report["status"] == "completed" and report["mode"] == "dry-run"
    assert len(rows) == 72 and report["paired_valid_variants"] == 36
    assert Counter(row["suite"] for row in rows) == {"consistency": 32, "review_repair": 24, "holdout": 16}
    assert [source["variants"] for source in report["sources"].values()] == [16, 12, 8]
    for source in report["sources"].values():
        path = bench_root / source["file"]
        assert sha256(path.read_bytes()).hexdigest() == fixtures[source["file"]] == source["sha256"]
    assert not (bench_root / ".agent_v2").exists()
    for mode in benchmark.MODES:
        arm = [row for row in rows if row["mode"] == mode]
        summary = report["summary"][mode]
        assert (summary["valid"], summary["problem_cases"], summary["clean_cases"]) == (36, 18, 18)
        assert summary["input_tokens"] == sum(row["input_tokens"] for row in arm)
        assert summary["output_tokens"] == sum(row["output_tokens"] for row in arm)
        assert summary["p50_seconds"] == median(row["elapsed_seconds"] for row in arm)
        assert summary["estimated_cost_rmb"] == pytest.approx(
            (summary["input_tokens"] + 2 * summary["output_tokens"]) / 1_000_000)
    differences = report["differences"]
    assert "medical_boundary_problem" in [row["case_id"] for row in differences["v3_recovers"]]
    assert len(differences["v3_new_false_positives"]) == 1
    assert "zh-evening_bus-1" in [row["case_id"] for row in differences["v3_misses"]]
    assert report["committee"]["dropped_unanchored_count"] == 1
    assert report["committee"]["conflict_resolutions"] == 1
    assert report["committee"]["pov_supplement"]["primary_batches"] == 36
    assert report["committee"]["pov_supplement"]["source_rechecks"] == 0
    assert report["committee"]["roles"]["continuity_critic"]["mean_tool_calls"] == pytest.approx(1 / 36)
    for section in ("## 总体对照", "## 委员会观测", "## 逐样本差异", "V2 正常但 V3.2 新增误报"):
        assert section in markdown
    assert "离线假响应" in markdown


def test_limit_two_preserves_normal_problem_pair_and_arm_order(bench_root):
    assert benchmark.main(["--dry-run", "--suite", "review_repair", "--limit", "2"], root=bench_root) == 0
    report, _ = read_output(bench_root)
    rows = report["results"]
    assert report["selected_variants"] == report["paired_valid_variants"] == 2
    assert [row["case_id"] for row in rows] == ["zh-key_custody-0"] * 2 + ["zh-key_custody-1"] * 2
    assert [row["mode"] for row in rows] == ["single", "committee", "committee", "single"]
    assert [row["expected_problem"] for row in rows] == [False, False, True, True]


def test_cumulative_budget_stops_and_preserves_completed_results(bench_root):
    assert benchmark.main(["--dry-run", "--suite", "review_repair", "--max-budget", "0.04"],
                          root=bench_root) == 0
    report, markdown = read_output(bench_root)
    rows = report["results"]
    assert report["status"] == "budget_stopped"
    assert 0 < len(rows) < 24 and any(row["valid_response"] for row in rows)
    assert not rows[-1]["valid_response"] and "预算硬上限" in rows[-1]["error"]
    assert 0 < report["budget_used_rmb"] <= report["max_budget_rmb"]
    assert report["budget_used_rmb"] == pytest.approx(sum(row["budget_used_rmb"] for row in rows))
    assert "已完成结果保留" in markdown


def test_zero_budget_never_starts_a_sample(bench_root, monkeypatch):
    def unexpected(*args):
        pytest.fail("zero budget unexpectedly started a sample")

    monkeypatch.setattr(benchmark, "run_case", unexpected)
    _, report = benchmark.run(bench_root, suite="holdout", dry_run=True, max_budget=0)
    assert report["status"] == "budget_stopped" and report["results"] == []
    assert all(summary["valid_response_rate"] is None for summary in report["summary"].values())


def test_recall_and_false_positive_ignore_invalid_responses_and_unused_categories():
    def row(*, valid, problem, hit=None, alert=None, elapsed):
        return dict(valid_response=valid, expected_problem=problem, defect_detected=hit,
                    clean_alert=alert, anchor_valid=1, anchor_total=2, elapsed_seconds=elapsed,
                    requests=1, usage_calls=int(valid), input_tokens=10 if valid else None,
                    output_tokens=5 if valid else None, estimated_cost_rmb=.001 if valid else None,
                    reserved_cost_rmb=.01 if not valid else 0)

    summary = benchmark.summarize([
        row(valid=True, problem=True, hit=True, elapsed=1),
        row(valid=True, problem=True, hit=False, elapsed=3),
        row(valid=True, problem=False, alert=True, elapsed=4),
        row(valid=False, problem=False, elapsed=8),
    ])
    assert summary["valid_response_rate"] == .75
    assert summary["defect_recall"] == .5 and summary["clean_false_positive_rate"] == 1
    assert summary["anchor_hit_rate"] == .5
    assert (summary["mean_seconds"], summary["p50_seconds"], summary["p95_seconds"]) == (4, 3.5, 8)
    assert summary["input_tokens"] == 30 and summary["output_tokens"] == 15
    assert summary["estimated_cost_rmb"] == .003 and summary["reserved_cost_rmb"] == .01
    case = dict(input=dict(chapters=[dict(number=1, text="我走进了门。\n我停在楼梯旁。")]),
                judge_only=dict(expected_problem=False, category="重复", evidence=[]))
    issues = [dict(chapter=1, paragraph=2, quote="我走进了门。", category="重复"),
              dict(chapter=1, paragraph=1, quote="我走进了门。", category="语言")]
    assert not benchmark.score_issues(case, issues)["clean_alert"]


def test_money_reservation_is_kept_if_provider_omits_token_split():
    ledger = benchmark._BenchmarkLedger()
    budget = dict(calls=0, tokens=0, cost=0.0, hard_cost=.03, base_calls=1, base_tokens=100_000)
    reservation = ledger.reserve(budget, 2000, 8000, 0, dict(input_price=1., output_price=2.))
    ledger.settle(budget, reservation, dict(total_tokens=10))
    assert budget["cost"] == .018 and budget["tokens"] == 10000


@pytest.mark.parametrize(
    ("model", "base_url", "sampling", "token_parameter"),
    [
        ("configured-review-model", "https://local-mock.invalid/v1",
         {"temperature": REVIEW_TEMPERATURE}, "max_tokens"),
        ("gpt-6.2-sol", "https://api.openai.com/v1",
         {"reasoning_effort": "low", "service_tier": "default"}, "max_completion_tokens"),
    ],
)
def test_live_path_requests_share_model_and_sampling_with_offline_provider_double(
    bench_root, monkeypatch, model, base_url, sampling, token_parameter,
):
    (bench_root / ".env").write_text(
        f"OPENAI_COMPATIBLE_API_KEY=test-only-credential\nOPENAI_COMPATIBLE_BASE_URL={base_url}\n"
        f"AGENT_EDITOR_MODEL={model}\nAGENT_TEMPERATURE=0.9\nAGENT_OFFLINE=false\n", encoding="utf-8")
    for name in ("OPENAI_COMPATIBLE_API_KEY", "OPENAI_COMPATIBLE_BASE_URL", "AGENT_EDITOR_MODEL",
                 "AGENT_TEMPERATURE", "AGENT_OFFLINE"):
        # load_settings sets env entries from .env. Register missing entries
        # with monkeypatch so the test can remove them afterwards.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)

    seen = []
    guard = Lock()
    expected_base_url = base_url

    class Provider:
        def __init__(self, *, api_key, base_url, **kwargs):
            assert api_key == "test-only-credential" and base_url == expected_base_url
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def create(self, **request):
            raw = request["messages"][-1]["content"]
            payload = json.loads(raw)
            assert "judge_only" not in raw and "normal_replacement" not in raw and "expected_problem" not in raw
            assert request["model"] == model
            assert {key: request[key] for key in ("temperature", "reasoning_effort", "service_tier")
                    if key in request} == sampling
            assert {key for key in ("max_tokens", "max_completion_tokens") if key in request} == {token_parameter}
            assert request["response_format"] == {"type": "json_object"}
            with guard:
                seen.append(request["model"])
            if "工具" in payload:
                value = dict(content='{"findings":[]}', tool_calls=[])
            elif "对话" in payload:
                value = dict(findings=[])
            else:
                value = dict(issues=[], chapter_checks=[])
            return SimpleNamespace(id="mock-response", model=request["model"],
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)), finish_reason="stop")],
                usage=SimpleNamespace(model_dump=lambda: dict(prompt_tokens=40, completion_tokens=20, total_tokens=60)))

    monkeypatch.setattr(openai, "OpenAI", Provider)
    _, report = benchmark.run(bench_root, suite="review_repair", dry_run=False, limit=1, prices=(1., 2.))
    assert report["mode"] == "live" and report["paired_valid_variants"] == 1
    assert report["temperature"] == sampling.get("temperature")
    assert report["reasoning_effort"] == sampling.get("reasoning_effort")
    assert len(seen) == sum(row["requests"] for row in report["results"])
    assert {row["committee"] is not None for row in report["results"]} == {True, False}
    assert not (bench_root / ".agent_v2").exists()
