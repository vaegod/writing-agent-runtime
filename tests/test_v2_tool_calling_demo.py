import json
from pathlib import Path
import shutil

import pytest

from evaluation import v3_tool_calling_demo as demo


@pytest.fixture
def demo_root(tmp_path):
    source = Path(__file__).resolve().parents[1]
    shutil.copytree(source / "skills", tmp_path / "skills")
    for name in ("本机规则.md", "投稿指南_腾讯文档_清洗版.md"):
        shutil.copyfile(source / name, tmp_path / name)
    return tmp_path


def test_dry_run_fetches_history_with_both_tools_and_publishes_full_trace(demo_root, capsys):
    assert demo.main(["--dry-run"], root=demo_root) == 0
    output, = (demo_root / "evaluation/v3_tool_runs").iterdir()
    assert {path.name for path in output.iterdir()} == {"results.json", "tool_trace_report.md"}
    results = json.loads((output / "results.json").read_text(encoding="utf-8"))
    markdown = (output / "tool_trace_report.md").read_text(encoding="utf-8")
    assert (results["mode"], results["status"], len(results["results"])) == ("dry-run", "completed", 2)
    for case, result in zip(demo.CASES, results["results"], strict=True):
        assert result["case_id"] == case.id and result["input_chapters"] == [len(case.chapters)]
        assert 4 <= result["chapter_count"] <= 5 and result["manuscript_chars"] > 700
        assert result["tool_calls"] == 2 and result["verified_finding"]
        trace = result["trace"]
        tools = trace["tool_calls"]
        assert [row["payload"]["tool_name"] for row in tools] == ["query_story_graph", "get_chapter_excerpt"]
        assert all(row["outcome"] == "ok" and row["duration_ms"] >= 0 for row in tools)
        for tool in tools:
            assert any(source["quote"] == case.history_quote for source in tool["payload"]["result"]["sources"])
            assert tool["payload"]["arguments"]
        assert result["findings"][0]["related_evidence"][0]["quote"] == case.history_quote
        assert trace["status"] == "completed" and trace["usage"]["requests"] == 3
        assert trace["arbitration"]["runs"][0]["issues"] == 1
        assert case.id in markdown and case.current_quote in markdown and case.history_quote in markdown
    assert "query_story_graph,get_chapter_excerpt" in capsys.readouterr().out
    assert not (demo_root / ".agent_v2").exists()


def test_demo_budget_guard_creates_reports_without_spending_when_cap_is_zero(demo_root):
    paths, report = demo.run(demo_root, dry_run=True, max_budget=0, limit=1)
    assert report["status"] == "budget_stopped" and report["budget_used_rmb"] == 0
    assert report["results"] == []
    assert all(path.is_file() for path in paths.values())


def test_unverified_model_answer_cannot_finish_cross_chapter_review(demo_root, monkeypatch):
    def no_retrieval(case):
        def respond(*args):
            return dict(text='{"content":"{\\"findings\\":[]}","tool_calls":[]}', finish_reason="stop",
                        usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120})
        return respond

    monkeypatch.setattr(demo, "_offline_transport", no_retrieval)
    assert demo.main(["--dry-run", "--limit", "1"], root=demo_root) == 1
    output, = (demo_root / "evaluation/v3_tool_runs").iterdir()
    report = json.loads((output / "results.json").read_text(encoding="utf-8"))
    result, = report["results"]
    assert result["status"] == "recoverable_error" and "缺少历史检索证据" in result["error"]
    assert not result["verified_finding"] and result["tool_calls"] == 0
    assert result["trace"]["usage"]["requests"] == 2
