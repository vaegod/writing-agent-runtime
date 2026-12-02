import json

import pytest

from agent_runtime.evaluation_review import summarize_ratings


def setup(tmp_path):
    (tmp_path / "blind_mapping.json").write_text(json.dumps([
        {"sample_id": "a", "origin": "case_full_0/body.txt"},
        {"sample_id": "b", "origin": "case_direct_0/body.txt"}]), encoding="utf-8")
    return tmp_path / "ratings.json"


def test_unfilled_ratings_remain_unknown(tmp_path):
    path = setup(tmp_path)
    path.write_text(json.dumps([{"sample_id": "a", "coherence": None, "character_consistency": None, "readability": None}]), encoding="utf-8")
    result = summarize_ratings(tmp_path, [path])
    assert result["rated_samples"] == 0 and result["groups"]["full"]["coherence"] is None


def test_independent_reviews_keep_disagreement(tmp_path):
    path = setup(tmp_path)
    path.write_text(json.dumps([
        {"sample_id": "a", "reviewer": "reader_1", "coherence": 5, "character_consistency": 4, "readability": 4, "evidence": "有明确因果"},
        {"sample_id": "a", "reviewer": "reader_2", "coherence": 3, "character_consistency": 4, "readability": 3, "evidence": "转折缺少铺垫"}]), encoding="utf-8")
    result = summarize_ratings(tmp_path, [path])
    assert result["samples_with_two_reviewers"] == 1
    assert result["disagreements"]["a"]["coherence"] == 2


def test_duplicate_scores_and_missing_evidence_are_rejected(tmp_path):
    path = setup(tmp_path)
    row = {"sample_id": "a", "reviewer": "one", "coherence": 4, "character_consistency": 4, "readability": 4, "evidence": ""}
    path.write_text(json.dumps([row]), encoding="utf-8")
    with pytest.raises(ValueError, match="evidence"):
        summarize_ratings(tmp_path, [path])
    row["evidence"] = "quote"
    path.write_text(json.dumps([row, row]), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        summarize_ratings(tmp_path, [path])
