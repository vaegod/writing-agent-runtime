"""Validate review citations before allowing an automatic prose revision.

Exact citations establish provenance, not the truth of an editorial judgement.
Unverifiable opinions remain visible for the author to decide.
"""
from __future__ import annotations

from typing import Any
import re

from .story_state import body_sections

SEMANTIC_CATEGORIES = frozenset({"ownership", "knowledge", "timeline", "location",
                                 "pov", "causality", "payoff", "character"})
REVIEW_CONTRACT = {
    "passed": True, "summary": "string",
    "issues": [{"category": "ownership|knowledge|timeline|location|pov|causality|payoff|character",
                "severity": "must_fix|optional|keep|uncertain", "section_number": 1,
                "quote": "exact quote from BODY in this section",
                "reason": "reader-visible problem, distinguishing dialogue from narration",
                "fix": "smallest correction, no invented facts",
                "related_evidence": [{"source": "body", "section_number": 1, "quote": "exact BODY quote"}]}],
    "revision_plan": ["string"],
}


def normalize_related_evidence(value: Any, sections: dict[int, str], setting: str) -> tuple[list[dict], list[dict]]:
    """Canonicalize only references whose exact text and unique source are verified.

    An explicit wrong section is never silently reassigned. Source names cannot
    address files, historical references or pending proposals.
    """
    if not isinstance(value, list):
        raise ValueError("related evidence must be a list")
    normalized, changes = [], []
    for index, raw in enumerate(value):
        item = raw
        if isinstance(raw, str):
            section_match = re.fullmatch(r"(?:section\s*|第)?(\d+)(?:节)?\s*[：:]\s*(.+)", raw, re.I | re.S)
            setting_match = re.fullmatch(r"(?:setting|设定)\s*[：:]\s*(.+)", raw, re.I | re.S)
            if section_match:
                item = {"source": "body", "section_number": int(section_match[1]), "quote": section_match[2]}
            elif setting_match:
                item = {"source": "setting", "quote": setting_match[1]}
            else:
                candidates = [{"source": "body", "section_number": number, "quote": raw}
                              for number, text in sections.items() if raw and raw in text]
                if raw and raw in setting:
                    candidates.append({"source": "setting", "quote": raw})
                if len(candidates) != 1:
                    raise ValueError("plain reference has no unique verified source")
                item = candidates[0]
        if not isinstance(item, dict) or not isinstance(item.get("quote"), str) or len(item["quote"].strip()) < 4:
            raise ValueError("related reference lacks exact evidence")
        source = item.get("source", "body")
        if source == "body":
            number = item.get("section_number")
            if type(number) is not int or number not in sections or item["quote"] not in sections[number]:
                raise ValueError("related evidence does not match the cited body section")
            canonical = {"source": "body", "section_number": number, "quote": item["quote"]}
        elif source == "setting":
            if not setting or item["quote"] not in setting or "section_number" in item:
                raise ValueError("setting evidence must match the current adopted setting, without a section number")
            canonical = {"source": "setting", "quote": item["quote"]}
        else:
            raise ValueError("untrusted evidence source")
        normalized.append(canonical)
        if canonical != raw:
            changes.append({"reference_index": index, "original": raw, "canonical": canonical})
    return normalized, changes


def audit_review(payload: dict[str, Any], body: str, *, partial: bool = False, setting: str = "") -> dict[str, Any]:
    sections = body_sections(body)
    accepted, rejected, warnings, normalizations = [], [], [], []
    for index, issue in enumerate(payload.get("issues", [])):
        error = None
        if not isinstance(issue, dict):
            error = "finding has no structured body evidence"
        elif issue.get("category") not in SEMANTIC_CATEGORIES:
            error = "category is outside model narrative review; mechanics belong to code"
        elif issue.get("severity") not in {"must_fix", "optional", "keep", "uncertain"}:
            error = "unknown severity"
        elif partial and issue.get("category") == "payoff":
            error = "unwritten ending is outside partial recheck scope"
        else:
            number, quote = issue.get("section_number"), issue.get("quote")
            if (type(number) is not int or number not in sections or not isinstance(quote, str)
                    or len(quote.strip()) < 4 or quote not in sections[number]):
                error = "quote does not identify the claimed body section"
            elif not isinstance(issue.get("reason"), str) or not issue["reason"].strip():
                error = "finding lacks a reader-visible reason"
            elif issue.get("severity") == "must_fix" and (
                    not isinstance(issue.get("fix"), str) or not issue["fix"].strip()):
                error = "blocking finding lacks a concrete correction"
            else:
                try:
                    related, changes = normalize_related_evidence(issue.get("related_evidence", []), sections, setting)
                    issue = {**issue, "related_evidence": related}
                    normalizations.extend({"issue_index": index, **change} for change in changes)
                except ValueError as exc:
                    error = str(exc)
        if error:
            rejected.append({"index": index, "reason": error, "finding": issue})
        elif issue["severity"] == "must_fix":
            accepted.append(issue)
        else:
            warnings.append(issue)
    raw_passed = payload.get("passed") is True
    # Never turn an unsupported negative model judgement into an automatic pass.
    decision = ("manual_review" if partial and accepted else "revise" if accepted
                else "pass" if raw_passed else "manual_review")
    return {"decision": decision, "model_passed": raw_passed, "accepted": accepted,
            "rejected": rejected, "warnings": warnings,
            "normalizations": normalizations,
            "author_scope_guard": bool(partial and accepted),
            "limitation": "citations verify source text, not semantic correctness"}
