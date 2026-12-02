"""Persistent generation-call budgets with conservative unknown-usage handling."""
import json
from typing import Any


class BudgetExceeded(ValueError):
    pass


def ensure_budget(model: dict[str, Any], settings) -> dict[str, Any]:
    budget = model.setdefault("budget", {})
    for key, value in {"max_calls": settings.run_max_calls, "max_tokens": settings.run_max_tokens,
                       "attempts": 0, "charged_tokens": 0, "reported_tokens": 0,
                       "unknown_usage_attempts": 0}.items():
        budget.setdefault(key, value)
    return budget


def reserve(model: dict[str, Any], settings, messages, max_output: int) -> int:
    budget = ensure_budget(model, settings)
    # UTF-8 bytes intentionally overestimate ordinary byte-tokenized model input.
    # This is a planning estimate, not a billing meter.
    reservation = len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) + max_output
    if budget["attempts"] >= budget["max_calls"]:
        raise BudgetExceeded("Generation call budget exhausted; increase the task budget to continue")
    if budget["charged_tokens"] + reservation > budget["max_tokens"]:
        raise BudgetExceeded("Generation token budget cannot cover the next request; increase the task budget")
    budget["attempts"] += 1
    budget["charged_tokens"] += reservation
    budget["unknown_usage_attempts"] += 1
    return reservation


def settle(model: dict[str, Any], usage: dict[str, int], reservation: int) -> None:
    total = usage.get("total_tokens")
    if type(total) is not int or total < 0:
        return  # Never treat an unknown or failed request as free.
    budget = model["budget"]
    budget["charged_tokens"] += total - reservation
    budget["reported_tokens"] += total
    budget["unknown_usage_attempts"] -= 1
