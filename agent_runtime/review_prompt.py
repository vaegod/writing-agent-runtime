"""Production review instruction shared with the reliability evaluator.

The compact semantic candidate was rejected after a paired evaluation found
payoff and kinship misses. Keep the original semantic profile."""
import re

from .story_state import body_sections


def build_review_instruction(body: str, *, feedback: str = "", title_lead: str = "", partial: bool = False) -> str:
    measured = len(re.sub(r"\s", "", body))
    prompt = (
        "Review the generated story in one narrative continuity pass. Return JSON with "
        "`passed` (boolean), `summary`, `issues` (array), and `revision_plan` (array). "
        "Do not rewrite. Evaluate narrative facts, POV, causality and knowledge boundaries. "
        "Judge prose only from the BODY block, not third-person planning notes. "
        "Formatting and length are measured by code; do not report mechanical failures. "
        "Each issue must identify an exact BODY quote and section number, category, severity, "
        "reason and smallest fix. For a contradiction cite both states in related_evidence. "
        "Dialogue addressing the narrator by name does not change first-person POV. "
        "Read every event in chronological order, including later handoffs, returns, travel and flashbacks. "
        "A later explicit transition updates the earlier state; do not call a resolved state change a contradiction. "
        "Do not suggest a spare key, new object, witness or undoing an adopted author setting. "
        "Optional style preferences and uncertain interpretations are not must_fix issues. "
        "Set passed=false only for reader-visible must_fix narrative problems.\n\n"
        f"MEASURED CHARACTERS:{measured}; SECTION NUMBERS:{list(body_sections(body))}\n"
        f"WRITER REVIEW FEEDBACK:\n{feedback}\n\n"
        + (f"TITLE/LEAD:\n{title_lead[:8_000]}\n\n" if not partial else "") + f"BODY:\n{body[:50_000]}"
    )
    if partial:
        prompt += ("\nPARTIAL DRAFT RECHECK: judge only written sections against the newly adopted setting. "
                   "The superseded outline and packaging are outside this edit decision. Do not require "
                   "an unwritten ending or paid-break hook. Separate genuine contradictions from physically "
                   "possible sequences and stylistic preferences; report uncertainty honestly.")
    return prompt
