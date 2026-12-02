"""Versioned, evidence-linked events. Narrative order is not temporal order."""
from __future__ import annotations
import copy
import hashlib
import json
import uuid
from .story_state import FIELDS, text_hash

EVENT_FIELDS = {**FIELDS, "item": FIELDS["item"] | {"holder"}}
EVENT_EXAMPLE = {"local_id": "e1", "kind": "item", "name": "唯一钥匙",
                 "attribute": "holder", "operation": "transition", "before": "同事",
                 "after": "我", "evidence": "同事把钥匙交还给我。",
                 "time_section": None, "preconditions": []}
EVENT_RULES = ("Optional story_events contains explicit state changes or assertions with exact evidence. "
    "Fields: local_id, kind, name, attribute, operation(assert|transition|availability), before(null if unknown), after, "
    "evidence, time_section(integer 0..1000 or null; NEVER a string such as section:1), preconditions(array). "
    "Use assert for observations, transition for changes, availability ONLY for explicit character knowledge not-before rules. "
    "item.owner is legal ownership; item.holder is physical possession. Never convert owner to holder. "
    "character.knowledge adds a named topic, never removes prior knowledge. "
    "availability is only an explicit author knowledge NOT-BEFORE constraint: after=topic, time_section=earliest allowed anchor; "
    "never infer it merely because a character learns something at a later time. "
    "preconditions use kind,name,attribute,value. These are model proposals, not confirmed truth. "
    "Use confirmed event state over legacy flat facts; an unknown event state is not a fact. "
    "Do not infer chronological order from section numbers. story_relations optionally uses "
    "left,right,relation(before|after|same_time), with source:local_id references.")


def fact_key(row):
    return f"{row['kind']}:{row['name']}:{row['attribute']}"


class EventLedger:
    def __init__(self, data=None):
        self.data = copy.deepcopy(data or {})
        for key, default in (("schema_version", 1), ("version", 0), ("events", {}),
                             ("relations", []), ("coverage", {}), ("rejected", []), ("history", [])):
            self.data.setdefault(key, default)

    @staticmethod
    def _validate(raw, text):
        if not isinstance(raw, dict):
            raise ValueError("Event must be an object")
        kind, name, attr = raw.get("kind"), raw.get("name"), raw.get("attribute")
        if not isinstance(kind, str) or not isinstance(attr, str) or kind not in EVENT_FIELDS or attr not in EVENT_FIELDS[kind] or not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise ValueError("Invalid event entity or attribute")
        if raw.get("operation", "assert") not in {"assert", "transition", "availability"}:
            raise ValueError("Invalid event operation")
        if raw.get("operation") == "availability" and (kind != "character" or attr != "knowledge"):
            raise ValueError("Availability only applies to a knowledge topic")
        for field in ("before", "after"):
            value = raw.get(field)
            if field == "before" and value is None:
                continue
            if attr == "alive":
                if type(value) is not bool:
                    raise ValueError("alive must be boolean")
            elif not isinstance(value, str) or not value.strip() or len(value) > 500:
                raise ValueError("Event values must be concise strings")
        if attr == "knowledge" and raw.get("before") is not None:
            raise ValueError("Knowledge events only add a topic")
        quote = raw.get("evidence")
        if not isinstance(quote, str) or len(quote.strip()) < 4 or len(quote) > 600:
            raise ValueError("Event needs exact source evidence")
        start = raw.get("start")
        if start is None:
            start = text.find(quote)
            if start < 0 or text.find(quote, start + 1) >= 0:
                raise ValueError("Evidence missing or ambiguous; choose an exact position")
        if type(start) is not int or start < 0 or text[start:start + len(quote)] != quote:
            raise ValueError("Evidence position does not match source")
        time_section = raw.get("time_section")
        if time_section is not None and (type(time_section) is not int or not 0 <= time_section <= 1000):
            raise ValueError("Invalid actual-time anchor")
        requirements = raw.get("preconditions", [])
        if not isinstance(requirements, list) or len(requirements) > 20:
            raise ValueError("Invalid event preconditions")
        for requirement in requirements:
            if (not isinstance(requirement, dict) or requirement.get("kind") not in EVENT_FIELDS
                    or requirement.get("attribute") not in EVENT_FIELDS[requirement["kind"]]
                    or not isinstance(requirement.get("name"), str) or not requirement["name"].strip()
                    or not isinstance(requirement.get("value"), (str, bool))):
                raise ValueError("Invalid precondition")
        return {key: copy.deepcopy(raw.get(key)) for key in ("kind", "name", "attribute", "before", "after")} | {
            "operation": raw.get("operation", "assert"), "evidence": quote, "start": start,
            "end": start + len(quote), "time_section": time_section,
            "preconditions": copy.deepcopy(requirements)}

    def ingest(self, source, text, rows, *, section=0):
        if not isinstance(rows, list) or len(rows) > 80:
            raise ValueError("At most 80 events per source")
        previous = {key: row for key, row in self.data["events"].items()
                    if row["source"] == source and row["status"] != "stale"}
        mapping, replacements = {}, {}
        local_ids = set()
        rejected = []
        for index, raw in enumerate(rows):
            try:
                event = self._validate(raw, text)
                local = raw.get("local_id", str(index + 1))
                if not isinstance(local, str) or not local or local in local_ids:
                    raise ValueError("Duplicate or invalid local event ID")
                local_ids.add(local)
                locator = (source, text_hash(text), event["start"], event["end"],
                           event["kind"], event["name"], event["attribute"], local)
                identifier = hashlib.sha256(json.dumps(locator, ensure_ascii=False).encode()).hexdigest()[:20]
                event.update(id=identifier, source=source, source_hash=text_hash(text), section=section,
                             local_id=local, status="candidate")
                old = previous.get(identifier)
                if old and {k: v for k, v in old.items() if k not in {"status", "confirmed_by"}} == {k: v for k, v in event.items() if k not in {"status", "confirmed_by"}}:
                    event["status"] = old["status"]
                    if "confirmed_by" in old:
                        event["confirmed_by"] = old["confirmed_by"]
                replacements[identifier] = event
                mapping[f"{source}:{local}"] = identifier
            except (ValueError, TypeError, KeyError) as exc:
                rejected.append({"source": source, "index": index, "reason": str(exc), "event": raw})
        changed = {key for key, old in previous.items()
                   if key not in replacements or replacements[key] != old}
        for key in changed:
            self.data["history"].append(copy.deepcopy(previous[key]))
            self.data["events"][key]["status"] = "stale"
        for edge in self.data["relations"]:
            if edge["left"] in changed or edge["right"] in changed:
                edge["status"] = "stale"
        if changed or set(replacements) - set(previous):
            self.data["coverage"].pop(source, None)
        self.data["events"].update(replacements)
        self.data["rejected"] = [r for r in self.data["rejected"] if r["source"] != source] + rejected
        self.data["version"] += 1
        return mapping

    def add_relations(self, rows, mapping=None, *, confirmed=False):
        if not isinstance(rows, list) or len(rows) > 240:
            raise ValueError("Invalid relation batch")
        mapping = mapping or {}
        for raw in rows:
            if not isinstance(raw, dict):
                raise ValueError("Relation must be an object")
            if not isinstance(raw.get("left"), str) or not isinstance(raw.get("right"), str):
                raise ValueError("Relation endpoints must be event IDs")
            left, right = mapping.get(raw.get("left"), raw.get("left")), mapping.get(raw.get("right"), raw.get("right"))
            relation = raw.get("relation")
            if left not in self.data["events"] or right not in self.data["events"] or relation not in {"before", "after", "same_time"}:
                raise ValueError("Relation references unknown events")
            if relation == "after":
                left, right, relation = right, left, "before"
            if relation == "same_time":
                left, right = sorted((left, right))
            if left == right:
                raise ValueError("Self relation is invalid")
            status = "confirmed" if confirmed else "candidate"
            if confirmed and any(self.data["events"][i]["status"] != "confirmed" for i in (left, right)):
                raise ValueError("Confirm relation endpoints first")
            existing = next((r for r in self.data["relations"]
                             if (r["left"], r["right"], r["relation"]) == (left, right, relation)), None)
            if existing:
                if existing["status"] != "confirmed":
                    existing["status"] = status
            else:
                self.data["relations"].append({"left": left, "right": right, "relation": relation, "status": status})
        self.data["version"] += 1
        self.graph()  # Throws on a confirmed cycle; caller commits transactionally.

    def invalidate(self, sources):
        changed = set()
        for event in self.data["events"].values():
            if event["status"] != "stale" and (event["source"] not in sources or text_hash(sources[event["source"]]) != event["source_hash"]):
                self.data["history"].append(copy.deepcopy(event))
                event["status"] = "stale"
                changed.add(event["id"])
        for relation in self.data["relations"]:
            if relation["left"] in changed or relation["right"] in changed:
                relation["status"] = "stale"
        for source, record in list(self.data["coverage"].items()):
            if source not in sources or record["hash"] != text_hash(sources[source]):
                del self.data["coverage"][source]
        if changed:
            self.data["version"] += 1

    def confirm(self, sources, event_ids=(), reject_ids=(), updates=(), relations=(), coverage=(), *, actor="author", add_events=()):
        snapshot = copy.deepcopy(self.data)
        try:
            self.invalidate(sources)
            added_ids = []
            for addition in add_events:
                source, raw = addition["source"], addition["event"]
                if source not in sources or not isinstance(raw, dict):
                    raise ValueError("Manual event must reference an active source")
                local_id = "author_" + uuid.uuid4().hex[:12]
                raw = {**raw, "local_id": local_id}
                self._validate(raw, sources[source])  # Invalid author input is rejected, not partially saved.
                current = [copy.deepcopy(e) for e in self.data["events"].values()
                           if e["source"] == source and e["status"] not in {"stale", "rejected"}]
                section = int(source.split(":")[1]) if source.startswith("section:") else 0
                mapping = self.ingest(source, sources[source], current + [raw], section=section)
                added_ids.append(mapping[f"{source}:{local_id}"])
            for update in updates:
                identifier = update["id"]
                old = self.data["events"].get(identifier)
                if not old or old["status"] in {"stale", "rejected"}:
                    raise ValueError("Event is stale or missing")
                if set(update) - {"id", "kind", "name", "attribute", "before", "after", "time_section", "preconditions", "operation"}:
                    raise ValueError("Change source/entity by re-extracting; cannot silently move a quote")
                corrected = self._validate({**old, **update}, sources[old["source"]])
                if all(old.get(key) == value for key, value in corrected.items()):
                    continue
                self.data["history"].append(copy.deepcopy(old))
                old.update(corrected, status="candidate")
                self.data["coverage"].pop(old["source"], None)
                for edge in self.data["relations"]:
                    if identifier in (edge["left"], edge["right"]):
                        edge["status"] = "candidate"
            if set(event_ids) & set(reject_ids):
                raise ValueError("Cannot confirm and reject the same event")
            for identifiers, status in ((list(event_ids) + added_ids, "confirmed"), (reject_ids, "rejected")):
                for identifier in identifiers:
                    event = self.data["events"].get(identifier)
                    if not event or event["status"] == "stale":
                        raise ValueError("Event is stale or missing")
                    event["status"] = status
                    event["confirmed_by"] = actor
                    if status == "rejected":
                        for edge in self.data["relations"]:
                            if identifier in (edge["left"], edge["right"]):
                                edge["status"] = "stale"
            self.add_relations(list(relations), confirmed=True)
            for record in coverage:
                source, keys = record["source"], record["keys"]
                if source not in sources or not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
                    raise ValueError("Invalid confirmed source coverage")
                self.data["coverage"][source] = {"hash": text_hash(sources[source]), "keys": sorted(set(keys)), "confirmed_by": actor}
            self.data["version"] += 1
            self.graph()
        except Exception:
            self.data = snapshot
            raise

    def graph(self):
        active = {i: e for i, e in self.data["events"].items() if e["status"] == "confirmed"}
        parent = {i: i for i in active}
        def root(i):
            while parent[i] != i:
                i = parent[i]
            return i
        edges = [r for r in self.data["relations"] if r["status"] == "confirmed" and r["left"] in active and r["right"] in active]
        for edge in edges:
            if edge["relation"] == "same_time":
                parent[root(edge["right"])] = root(edge["left"])
        adjacency = {root(i): set() for i in active}
        for edge in edges:
            if edge["relation"] == "before":
                a, b = root(edge["left"]), root(edge["right"])
                if a == b:
                    raise ValueError("Temporal cycle within simultaneous events")
                adjacency[a].add(b)
        # Author-confirmed actual-time anchors order groups; narrative sections never do.
        anchors = {}
        for i, event in active.items():
            if event["time_section"] is not None:
                group = root(i)
                if group in anchors and anchors[group] != event["time_section"]:
                    raise ValueError("Simultaneous events have contradictory time anchors")
                anchors[group] = event["time_section"]
        for a, ta in anchors.items():
            for b, tb in anchors.items():
                if ta < tb:
                    adjacency[a].add(b)
        indegree = {i: 0 for i in adjacency}
        for children in adjacency.values():
            for child in children:
                indegree[child] += 1
        queue = [i for i, count in indegree.items() if count == 0]
        order = []
        while queue:
            i = queue.pop()
            order.append(i)
            for child in adjacency[i]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)
        if len(order) != len(adjacency):
            raise ValueError("Confirmed temporal relations form a cycle")
        reach = {}
        for i in reversed(order):
            result = set()
            for child in adjacency[i]:
                result |= {child} | reach[child]
            reach[i] = result
        return active, {i: root(i) for i in active}, reach

    def lookup(self, key, *, before_event=None):
        active, groups, reach = self.graph()
        rows = [e for e in active.values() if e["operation"] != "availability" and fact_key(e) == key and
                (before_event is None or before_event in groups and groups[before_event] in reach[groups[e["id"]]])]
        if rows and rows[0]["attribute"] == "knowledge":
            return {"status": "known", "values": sorted({e["after"] for e in rows}), "events": [e["id"] for e in rows]}
        latest = [e for e in rows if not any(groups[o["id"]] in reach[groups[e["id"]]] for o in rows)]
        values = list({json.dumps(e["after"], ensure_ascii=False): e["after"] for e in latest}.values())
        return {"status": "known" if len(values) == 1 else "unknown", "values": values, "events": [e["id"] for e in latest]}

    def view(self):
        active, groups, reach = self.graph()
        states = {key: self.lookup(key) for key in sorted({fact_key(e) for e in active.values()})}
        conflicts, gaps = [], []
        for key, state in states.items():
            if state["status"] == "unknown":
                gaps.append({"kind": "unresolved_order", "key": key, "events": state["events"]})
            for a in state["events"]:
                for b in state["events"]:
                    if a < b and groups[a] == groups[b] and active[a]["after"] != active[b]["after"] and active[a]["attribute"] != "knowledge":
                        conflicts.append({"kind": "simultaneous_states", "events": [a, b], "key": key})
        for identifier, event in active.items():
            requirements = list(event["preconditions"])
            if event["operation"] == "transition" and event["before"] is not None:
                requirements.append({**event, "value": event["before"]})
            for requirement in requirements:
                state = self.lookup(fact_key(requirement), before_event=identifier)
                if state["status"] != "known" or requirement["attribute"] == "knowledge" and requirement["value"] not in state["values"]:
                    gaps.append({"kind": "unverified_precondition", "event_id": identifier, "requirement": requirement})
                elif requirement["value"] not in state["values"]:
                    conflicts.append({"kind": "precondition_mismatch", "event_id": identifier,
                                      "requirement": requirement, "actual": state})
        return {"schema_version": 1, "version": self.data["version"],
                "events": list(self.data["events"].values()), "relations": self.data["relations"],
                "states": states, "conflicts": conflicts, "information_gaps": gaps,
                "coverage": self.data["coverage"], "rejected": self.data["rejected"],
                "batch_gaps": self.data.get("batch_gaps", []), "relation_errors": self.data.get("relation_errors", []),
                "established": bool(active)}

    def context(self, before_section=None):
        if before_section is None:
            return self.view()
        data = copy.deepcopy(self.data)
        data["events"] = {i: e for i, e in data["events"].items()
            if e["section"] < before_section and (e["time_section"] is None or e["time_section"] < before_section)}
        return EventLedger(data).view()
