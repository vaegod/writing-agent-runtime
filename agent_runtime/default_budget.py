"""Size automatic budgets to the chapter plan, preserving manual limits."""
import json
from pathlib import Path


def automatic_call_limit(settings, chapter_count):
    per_chapter = 4 if settings.writing_quality_checks else 3
    return min(settings.run_max_calls, max(20, 4 + per_chapter * chapter_count))


def refresh_default_budget(state, settings):
    budget = state.model["budget"]
    before = dict(budget)
    if "source" not in budget:
        manual = budget["max_calls"] != min(settings.run_max_calls, 20)
        events = Path(state.project_dir) / ".agent" / "events.jsonl"
        try:
            if events.is_file():
                manual = manual or any(json.loads(line).get("event") == "budget_updated"
                    for line in events.read_text(encoding="utf-8").splitlines() if line.strip())
        except (OSError, ValueError):
            manual = True  # Ambiguous provenance must never raise a user's limit.
        budget["source"] = "manual" if manual else "automatic"
    if budget["source"] == "automatic":
        budget["max_calls"] = max(budget["max_calls"], automatic_call_limit(settings, state.input["chapter_count"]))
    return budget != before
