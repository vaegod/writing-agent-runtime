"""Evidence-linked story facts, rebuilt by source when a chapter changes.

The ledger stores model extractions, not proof of semantic correctness. A quote
must occur in the current source before a fact can enter the writing context.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any


FIELDS = {
    "character": {"identity", "alive", "location", "knowledge", "relationship"},
    "item": {"owner", "holder", "location", "status"},
    "foreshadowing": {"status", "detail"},
    "timeline": {"time", "event"},
}
TRUST_LEVELS = {"pending", "accepted_draft", "author_confirmed"}
FACT_EXAMPLE = {
    "kind": "character", "name": "角色全名", "attribute": "location",
    "value": "当前位置", "evidence": "源文本中支持此事实的逐字短句",
}
FACT_RULES = ("story_delta is an array of up to 80 facts. Each fact has exactly kind, name, attribute, "
              "value, evidence. Use English enum values for kind and attribute, never translated labels. "
              "Kinds/attributes: character(identity,alive,location,knowledge,relationship); "
              "item(owner,holder,location,status); foreshadowing(status,detail); timeline(time,event). "
              "owner means ownership, holder means physical possession; never infer one from the other. "
              "alive must be a JSON boolean; all other values are concise strings. "
              "Foreshadowing status is planted/resolved/dropped. evidence must be an exact substring "
              "of the generated content or setting_markdown, not a summary or invented quote.")


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def body_sections(text: str) -> dict[int, str]:
    matches = list(re.finditer(r"(?m)^(\d+)[ \t]*$", text))
    if text.strip() and (not matches or text[:matches[0].start()].strip()):
        raise ValueError("Body must use numbered sections without an unnumbered preface")
    sections: dict[int, str] = {}
    for index, match in enumerate(matches):
        number = int(match.group(1))
        if number in sections:
            raise ValueError("Body contains duplicate section numbers")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections[number] = text[match.end():end].strip()
    return sections


class StoryLedger:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.data = copy.deepcopy(payload or {})
        self.data.setdefault("version", 0)
        self.data.setdefault("sources", {})
        self.data.setdefault("history", [])

    def replace_source(
        self, source: str, text: str, facts: Any, *, trust: str,
        path: str, section: int = 0,
    ) -> dict[str, Any]:
        if trust not in TRUST_LEVELS:
            raise ValueError("Invalid story fact trust level")
        if facts is not None and (not isinstance(facts, list) or len(facts) > 80):
            raise ValueError("story_delta must be a list of at most 80 facts")
        accepted, rejected = [], []
        seen: set[str] = set()
        for raw in facts or []:
            reason = self._invalid_fact(raw, text)
            if reason:
                rejected.append({"reason": reason, "fact": raw})
                continue
            fact = {key: copy.deepcopy(raw[key]) for key in FACT_EXAMPLE}
            identifier = f"{fact['kind']}:{fact['name']}:{fact['attribute']}"
            if identifier in seen:
                rejected.append({"reason": "duplicate fact key in source", "fact": raw})
                continue
            seen.add(identifier)
            accepted.append(fact)
        entry = {
            "hash": text_hash(text), "path": path, "section": section, "trust": trust,
            "facts": accepted, "rejected": rejected,
            "extraction": "not_extracted" if facts is None else "extracted",
        }
        previous = self.data["sources"].get(source)
        if previous == entry:
            return self.data
        if previous:
            self.data["history"].append({"source": source, "previous": previous})
        self.data["history"] = self.data["history"][-40:]
        self.data["sources"][source] = entry
        self.data["version"] += 1
        return self.data

    @staticmethod
    def _invalid_fact(raw: Any, text: str) -> str | None:
        if not isinstance(raw, dict) or any(key not in raw for key in FACT_EXAMPLE):
            return "missing typed fact fields"
        kind, name, attribute = raw["kind"], raw["name"], raw["attribute"]
        if not isinstance(kind, str) or kind not in FIELDS:
            return "unknown entity kind"
        if not isinstance(attribute, str) or attribute not in FIELDS[kind]:
            return "unknown entity attribute"
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            return "invalid entity name"
        value = raw["value"]
        if attribute == "alive":
            if type(value) is not bool:
                return "alive must be a boolean"
        elif not isinstance(value, str) or not value.strip() or len(value) > 500:
            return "value must be a concise string"
        if kind == "foreshadowing" and attribute == "status" and value not in {"planted", "resolved", "dropped"}:
            return "unknown foreshadowing status"
        evidence = raw["evidence"]
        if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 600:
            return "invalid evidence quote"
        if evidence not in text:
            return "evidence not found in current source"
        return None

    def confirm(self, *, setting_only: bool = False) -> dict[str, Any]:
        changed = False
        for source, entry in self.data["sources"].items():
            if setting_only and source != "setting":
                continue
            if entry["trust"] != "author_confirmed":
                entry["trust"] = "author_confirmed"
                changed = True
        if changed:
            self.data["version"] += 1
        return self.data

    def invalidate_stale(self, current_sources: dict[str, str]) -> dict[str, Any]:
        for source, entry in list(self.data["sources"].items()):
            text = current_sources.get(source)
            if text is None or text_hash(text) != entry["hash"]:
                self.data["history"].append({"source": source, "previous": entry, "reason": "source_changed"})
                if text is None:
                    del self.data["sources"][source]
                    self.data["version"] += 1
                else:
                    self.replace_source(source, text, None, trust="accepted_draft",
                                        path=entry["path"], section=entry["section"])
        self.data["history"] = self.data["history"][-40:]
        return self.data

    def view(self) -> dict[str, Any]:
        entities: dict[str, dict[str, Any]] = {kind: {} for kind in FIELDS}
        conflicts = []
        entries = sorted(self.data["sources"].items(), key=lambda pair: (pair[1]["section"], pair[0]))
        for source, entry in entries:
            if entry["trust"] == "pending":
                continue
            for fact in entry["facts"]:
                entity = entities[fact["kind"]].setdefault(fact["name"], {})
                previous = entity.get(fact["attribute"])
                if previous and previous["value"] != fact["value"] and fact["attribute"] == "identity":
                    conflicts.append({"entity": fact["name"], "attribute": "identity",
                                      "before": previous, "after": {**fact, "source": source}})
                    if previous["source"] == "setting":
                        continue
                entity[fact["attribute"]] = {
                    "value": fact["value"], "evidence": fact["evidence"], "source": source,
                    "path": entry["path"], "section": entry["section"], "trust": entry["trust"],
                }
        return {
            "version": self.data["version"], "entities": entities, "conflicts": conflicts,
            "unindexed_sources": [key for key, entry in entries if entry["extraction"] == "not_extracted"],
            "rejected_facts": sum(len(entry["rejected"]) for _, entry in entries),
        }

    def render(self, *, before_section: int | None = None, budget: int = 10000) -> str:
        ledger = self
        if before_section is not None:
            subset = copy.deepcopy(self.data)
            subset["sources"] = {key: entry for key, entry in subset["sources"].items()
                                 if entry["section"] < before_section}
            ledger = StoryLedger(subset)
        view = ledger.view()
        lines = ["Current story only. Pending proposals and references are not story facts."]
        for kind, entities in view["entities"].items():
            for name, fields in entities.items():
                for attribute, fact in fields.items():
                    line = json.dumps({"kind": kind, "name": name, "attribute": attribute, **fact}, ensure_ascii=False)
                    if sum(len(item) + 1 for item in lines) + len(line) > budget:
                        lines.append("Additional facts omitted by context budget; inspect source before assuming.")
                        return "\n".join(lines)
                    lines.append(line)
        if view["conflicts"]:
            lines.append("Identity conflicts exist: resolve them against current source documents.")
        if view["unindexed_sources"]:
            lines.append("Some sources have no fact extraction; absence here does not prove absence in the story.")
        return "\n".join(lines)
