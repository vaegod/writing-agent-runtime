"""Conservative impact analysis of confirmed event state and author scope."""
import hashlib
import json
from .event_ledger import EventLedger, fact_key
from .story_state import body_sections, text_hash

SUPPORTED = {("item", "holder"), ("item", "location"), ("character", "location"),
             ("character", "knowledge"), ("character", "identity")}


def fingerprint(body, setting, ledger, scope, editable):
    return hashlib.sha256(json.dumps({"body": text_hash(body), "setting": text_hash(setting),
        "events": ledger.data, "scope": scope, "editable": editable}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def analyze_change(body, setting, ledger: EventLedger, *, scope=None, editable=None):
    sections = body_sections(body)
    active, groups, reach = ledger.graph()
    setting_hash = text_hash(setting)
    setting_events = [e for e in ledger.data["events"].values()
                      if e["source"] == "setting" and e["source_hash"] == setting_hash and e["status"] not in {"stale", "rejected"}]
    rules = [e for e in setting_events if e["status"] == "confirmed"]
    pending = {e["id"] for e in setting_events if e["status"] == "candidate"}
    from_section = scope.get("from_section") if isinstance(scope, dict) else None
    scope_known = isinstance(scope, dict) and scope.get("confirmed") is True and type(from_section) is int and (from_section >= 1 or from_section == 0 and scope.get("mode") == "global")
    # Multiple contradictory constraints for the same key cannot silently pick the last.
    keys = {fact_key(e) for e in rules}
    values = {key: {json.dumps(e["after"], ensure_ascii=False): e["after"] for e in rules if fact_key(e) == key} for key in keys}
    rule_conflicts = [key for key, candidates in values.items() if len(candidates) != 1 and not key.endswith(":knowledge")]
    unsupported = [fact_key(e) for e in rules if (e["kind"], e["attribute"]) not in SUPPORTED]
    rows = []
    for number, prose in sections.items():
        source = f"section:{number}"
        events = [e for e in ledger.data["events"].values()
                  if e["source"] == source and e["source_hash"] == text_hash(prose) and e["status"] not in {"stale", "rejected"}]
        reasons, evidence, unknown = [], [], []
        coverage = ledger.data["coverage"].get(source, {})
        covered = coverage.get("hash") == text_hash(prose) and keys.issubset(set(coverage.get("keys", [])))
        if not scope_known:
            unknown.append("Author must confirm global/from-section scope")
        if not rules:
            unknown.append("No confirmed current-setting events; absence is not proof of no change")
        if rule_conflicts or unsupported:
            unknown.append("Conflicting or unsupported setting constraints")
        if not covered:
            unknown.append("Related entity/attribute coverage has not been confirmed")
        for event in events:
            requirements = event["preconditions"] + ([{**event, "value": event["before"]}]
                if event["operation"] == "transition" and event["before"] is not None else [])
            if event["operation"] == "assert":
                requirements += [{**event, "value": event["after"]}]
            related = [r for r in requirements if fact_key(r) in keys]
            possible_alias = any(e["kind"] == event["kind"] and e["attribute"] == event["attribute"] for e in rules)
            if event["status"] == "candidate" and possible_alias:
                pending.add(event["id"])
                unknown.append("Related entity mapping or event meaning is not confirmed")
            if not related and fact_key(event) not in keys:
                continue
            if event["status"] != "confirmed":
                pending.add(event["id"])
                unknown.append("Relevant event is not confirmed")
                continue
            if event["time_section"] is None:
                pending.add(event["id"])
                unknown.append("Actual event time is unknown; narrative position is not a timestamp")
                continue
            if not scope_known or event["time_section"] < from_section:
                continue
            for requirement in related:
                key = fact_key(requirement)
                if requirement["attribute"] == "knowledge":
                    bounds = [e for e in rules if fact_key(e) == key and e["operation"] == "availability" and e["after"] == requirement["value"]]
                    if any(e["time_section"] is None for e in bounds):
                        unknown.append("Knowledge bound is missing an author-confirmed actual time")
                    for bound in bounds:
                        if bound["time_section"] is not None and event["time_section"] < bound["time_section"]:
                            reasons.append({"key": key, "required": requirement["value"], "event_id": event["id"],
                                "not_before": bound["time_section"], "changed_by": [bound["id"]], "depends_on": []})
                            evidence.append({"source": source, "quote": event["evidence"], "event_id": event["id"]})
                    # Adding knowledge is monotone; unrelated known topics are not contradictions.
                    continue
                if len(values[key]) != 1:
                    continue
                expected = next(iter(values[key].values()))
                if event["operation"] == "transition" and event["time_section"] == from_section:
                    boundary_rules = [e for e in rules if fact_key(e) == key]
                    before_boundary = any(groups[e["id"]] in reach[groups[event["id"]]] or groups[e["id"]] == groups[event["id"]] for e in boundary_rules)
                    after_boundary = any(groups[event["id"]] in reach[groups[e["id"]]] for e in boundary_rules)
                    if before_boundary and event["after"] == expected:
                        continue
                    if not before_boundary and not after_boundary:
                        unknown.append("Transfer relative to the effect boundary requires a confirmed relation")
                        continue
                # Confirmed transitions after the boundary may legitimately update its initial state.
                transitions = [e for e in active.values() if e["source"] != "setting"
                    and fact_key(e) == key and e["operation"] == "transition"
                    and e["time_section"] is not None and e["time_section"] >= from_section
                    and groups[event["id"]] in reach[groups[e["id"]]]]
                unordered = [e for e in active.values() if e["source"] != "setting"
                    and e["id"] != event["id"] and fact_key(e) == key and e["operation"] == "transition"
                    and e["time_section"] is not None and from_section <= e["time_section"] <= event["time_section"]
                    and groups[event["id"]] not in reach[groups[e["id"]]]
                    and groups[e["id"]] not in reach[groups[event["id"]]]]
                if unordered:
                    unknown.append("Potential intervening transfer/movement has unresolved order")
                    continue
                latest = [e for e in transitions if not any(groups[o["id"]] in reach[groups[e["id"]]] for o in transitions)]
                candidate_values = {json.dumps(e["after"], ensure_ascii=False): e["after"] for e in latest}
                if len(candidate_values) > 1:
                    unknown.append("Intervening state is ambiguous")
                    continue
                if candidate_values:
                    expected = next(iter(candidate_values.values()))
                if requirement["value"] != expected:
                    reasons.append({"key": key, "required": requirement["value"], "current": expected,
                                    "event_id": event["id"], "depends_on": [e["id"] for e in latest],
                                    "changed_by": [e["id"] for e in rules if fact_key(e) == key]})
                    evidence.append({"source": source, "quote": event["evidence"], "event_id": event["id"]})
        impact = "affected" if reasons else "unknown" if unknown else "unaffected"
        rows.append({"section_number": number, "impact": impact,
                     "editable": editable is None or number in editable, "reasons": reasons,
                     "evidence": evidence, "information_gaps": sorted(set(unknown))})
    protected = [r["section_number"] for r in rows if not r["editable"] and r["impact"] != "unaffected"]
    unknown_sections = [r["section_number"] for r in rows if r["information_gaps"]]
    allowed = [r["section_number"] for r in rows if r["impact"] == "affected" and r["editable"]]
    ready = scope_known and bool(rules) and not pending and not protected and not unknown_sections and not rule_conflicts and not unsupported
    return {"fingerprint": fingerprint(body, setting, ledger, scope, editable), "scope": scope,
            "sections": rows, "affected_sections": allowed, "unknown_sections": unknown_sections,
            "protected_sections": protected, "event_ids_needing_confirmation": sorted(pending),
            "ready": ready, "auto_revision_allowed": ready,
            "setting_evidence": [{"event_id": e["id"], "quote": e["evidence"], "key": fact_key(e), "value": e["after"]} for e in rules],
            "limitations": "Only confirmed, indexed event constraints are analyzed; this is not a literary review."}
