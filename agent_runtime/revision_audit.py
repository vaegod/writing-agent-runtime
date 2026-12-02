"""Deterministic revision evidence; does not measure semantic correctness."""
import difflib

from .story_state import body_sections, text_hash


def audit_revision(before: str, after: str, declared: list[int], checks=None):
    old, new = body_sections(before), body_sections(after)
    allowed = set(declared)
    changed = [number for number in sorted(set(old) | set(new)) if old.get(number) != new.get(number)]
    unexpected = [number for number in changed if number not in allowed]
    sections = [{"section_number": number, "changed": number in changed,
                 "declared_affected": number in allowed,
                 "before_hash": text_hash(old.get(number, "")), "after_hash": text_hash(new.get(number, "")),
                 "check": (checks or {}).get(str(number), {"status": "not_independently_checked"})}
                for number in sorted(set(old) | set(new))]
    diff = "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                         fromfile="before", tofile="after", lineterm=""))
    return {"sections": sections, "changed_sections": changed, "unexpected_changes": unexpected,
            "preservation_pass": not unexpected, "semantic_coverage": "requires_human_review"}, diff
