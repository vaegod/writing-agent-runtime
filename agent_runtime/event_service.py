"""Service operations for event evidence and bounded setting-change revision."""
import copy
import json
import uuid
from pathlib import Path
from .event_ledger import EventLedger, EVENT_EXAMPLE, EVENT_RULES
from .change_impact import analyze_change
from .story_state import body_sections


class EventServiceMixin:
    def _sync_events(self, state):
        ledger = EventLedger(state.story_state.get("event_ledger"))
        sources = {key: row[0] for key, row in self._story_sources(state).items()}
        ledger.invalidate(sources)
        state.story_state["event_ledger"] = ledger.data
        return ledger

    def _record_event_source(self, state, source, text, rows, section=0):
        ledger = self._sync_events(state)
        if rows is not None:
            try:
                ledger.ingest(source, text, rows, section=section)
            except ValueError as exc:
                ledger.data["rejected"].append({"source": source, "reason": str(exc), "event": rows})
        state.story_state["event_ledger"] = ledger.data
        state.input.pop("change_impact_cache", None)

    def _capture_event_change(self, state):
        return {"id": uuid.uuid4().hex[:12], "before_setting": self._artifact_text(state, "setting", allow_missing=True),
                "before_body": self._artifact_text(state, "body", allow_missing=True),
                "before_events": copy.deepcopy(self._sync_events(state).data), "scope": None, "completed": False,
                "editable_sections": copy.deepcopy(state.input.get("editable_sections"))}

    def _check_event_write(self, state, expected_revision):
        if expected_revision is not None and expected_revision != state.revision:
            raise ValueError("Task version changed; refresh before changing events")
        if state.status in {"running", "cancelling", "cancelled", "completed"}:
            raise ValueError("Event writes require an unfinished idle task")

    def _confirm_events(self, state, store, event_ids, reject_ids, updates, relations, coverage, expected_revision, actor, add_events):
        if expected_revision is None:
            raise ValueError("expected_revision is required for event confirmation")
        self._check_event_write(state, expected_revision)
        if state.input.get("demo_fixture") and actor == "author":
            actor = "demo_ui"
        ledger = self._sync_events(state)
        ledger.confirm({key: row[0] for key, row in self._story_sources(state).items()},
                       event_ids, reject_ids, updates, relations, coverage, actor=actor, add_events=add_events)
        state.story_state["event_ledger"] = ledger.data
        state.input.pop("change_impact_cache", None)
        if state.input.get("event_impact_blocked"):
            report = self._change_impact(state)
            if report["ready"]:
                state.status = "created"
                state.input.pop("event_impact_blocked", None)
        store.save(state)
        store.event("story_events_confirmed", state, event_ids=event_ids, rejected=reject_ids, actor=actor)
        return self.get_story_state(state.run_id)

    def _extract_event_sources(self, state, store, sources, expected_revision):
        if expected_revision is None:
            raise ValueError("expected_revision is required for batch event extraction")
        self._check_event_write(state, expected_revision)
        active = self._story_sources(state)
        if not sources or len(sources) > 13 or len(set(sources)) != len(sources) or any(s not in active for s in sources):
            raise ValueError("Select distinct active setting/section sources")
        from .workflow import setting_body
        public = {source: setting_body(active[source][0]) if source == "setting" else active[source][0] for source in sources}
        response = self._provider_chat([
            {"role": "system", "content": "Extract explicit story events as proposals, never judge or rewrite. "
             "Return JSON events_by_source: {source: [event]}, relations: [{left: source:local_id, right: source:local_id, "
             "relation: before|after|same_time}]. Return every requested source, empty array if no explicit events. "
             + EVENT_RULES + "\nExample event: " + json.dumps(EVENT_EXAMPLE, ensure_ascii=False)
             + "\nUse EXACT source keys from the user data, return every requested source. "
             "Integer/null time_section only. Relations must reference actual local_id values, never the literal word local_id. "
             "Do not move a setting quote into a body source."},
            {"role": "user", "content": json.dumps(public, ensure_ascii=False)}],
            temperature=0.0, max_tokens=self.settings.agent_max_tokens, json_mode=True, enable_thinking=False, state=state)
        self._record_response(state, response, "story_events_extract")
        store.save(state)
        # No repair/extra requests: failed structured extraction remains reviewable.
        payload = json.loads(response.text)
        extracted = payload.get("events_by_source")
        if not isinstance(extracted, dict) or set(extracted) - set(sources):
            raise ValueError("Event extraction contains unknown sources")
        ledger = self._sync_events(state)
        mapping = {}
        ledger.data["batch_gaps"] = [{"source": s, "reason": "requested source missing from extraction"} for s in sources if s not in extracted]
        for source in extracted:
            rows = copy.deepcopy(extracted[source])
            if source == "setting" and isinstance(rows, list):
                offset = active[source][0].find(public[source])
                for row in rows:
                    if isinstance(row, dict) and type(row.get("start")) is int:
                        row["start"] += offset
            mapping.update(ledger.ingest(source, active[source][0], rows, section=active[source][2] or 0))
        ledger.data["relation_errors"] = []
        relation_rows = payload.get("relations", payload.get("story_relations", []))
        if not isinstance(relation_rows, list):
            ledger.data["relation_errors"].append({"reason": "relation output must be an array"})
        else:
            for row in relation_rows:
                try:
                    ledger.add_relations([row], mapping)
                except (ValueError, TypeError) as exc:
                    ledger.data["relation_errors"].append({"relation": row, "reason": str(exc)})
        state.story_state["event_ledger"] = ledger.data
        state.input.pop("change_impact_cache", None)
        store.save(state)
        store.event("story_events_extracted", state, sources=sources)
        return self.get_story_state(state.run_id)

    def _change_impact(self, state):
        ledger = self._sync_events(state)
        sources = self._story_sources(state)
        setting = sources.get("setting", ("", "", 0))[0]
        change = state.input.get("event_change", {})
        report = analyze_change(self._artifact_text(state, "body", allow_missing=True), setting, ledger,
            scope=change.get("scope"), editable=state.input.get("editable_sections", change.get("editable_sections")))
        report.update(change_id=change.get("id"), change_completed=change.get("completed", False),
                      event_impact_enabled=bool(state.input.get("event_impact_enabled", False)),
                      run_revision=state.revision)
        return report

    def _configure_impact(self, state, store, from_section, global_scope, enabled, expected_revision):
        if expected_revision is None:
            raise ValueError("expected_revision is required for impact configuration")
        self._check_event_write(state, expected_revision)
        if global_scope and from_section is not None:
            raise ValueError("Choose global scope OR a starting section")
        if from_section is not None and (type(from_section) is not int or not 1 <= from_section <= 1000):
            raise ValueError("Invalid starting section")
        if enabled is not None and type(enabled) is not bool:
            raise ValueError("enabled must be boolean")
        if "event_change" not in state.input:
            state.input["event_change"] = self._capture_event_change(state)
        if global_scope or from_section is not None:
            state.input["event_change"]["scope"] = {"from_section": 0 if global_scope else from_section,
                "mode": "global" if global_scope else "from_section", "confirmed": True}
        if enabled is not None:
            state.input["event_impact_enabled"] = enabled
        report = self._change_impact(state)
        state.input["change_impact_cache"] = report
        self._set_artifact(state, store, "change_impact", "修改影响.json", json.dumps(report, ensure_ascii=False, indent=2))
        if state.input.get("event_impact_blocked") and (report["ready"] or enabled is False):
            state.status = "created"
            state.input.pop("event_impact_blocked", None)
        store.save(state)
        store.event("change_impact_configured", state, scope=report["scope"], enabled=state.input.get("event_impact_enabled", False))
        report["run_revision"] = state.revision
        return report

    def _event_revision(self, state, store):
        """Return None for the legacy path, False for a safe pause, True after commit."""
        change = state.input.get("event_change", {})
        if not state.input.get("event_impact_enabled") or state.input.get("revision_kind") != "setting_change" or change.get("completed"):
            return None
        if state.input.get("pending_revision"):
            self._commit_revision(state, store)
            state.input["event_change"]["completed"] = True
            store.save(state)
            return True
        report = self._change_impact(state)
        state.input["change_impact_cache"] = report
        self._set_artifact(state, store, "change_impact", "修改影响.json", json.dumps(report, ensure_ascii=False, indent=2))
        if not report["ready"]:
            state.status = "blocked"
            state.input["event_impact_blocked"] = True
            store.save(state)
            store.event("event_impact_needs_confirmation", state, unknown=report["unknown_sections"],
                        protected=report["protected_sections"], events=report["event_ids_needing_confirmation"])
            return False
        allowed = report["affected_sections"]
        if not allowed:
            state.input["event_change"]["completed"] = True
            store.save(state)
            return True
        body = self._artifact_text(state, "body")
        cache = state.input.get("event_revision_cache")
        if cache and cache["fingerprint"] == report["fingerprint"]:
            replacements = {int(key): value for key, value in cache["replacements"].items()}
            deltas = cache["deltas"]
        else:
            response_payload, response = self._json_stage(state, "review",
                "<REVISION_MODE>Replace ONLY the affected numbered sections in the impact report. "
                "Return edits [{section_number, content, story_delta, story_events}]. Preserve all protected or "
                "unaffected sections and do not invent a spare object or undo the adopted setting.</REVISION_MODE>\n"
                + "IMPACT:\n" + json.dumps(report, ensure_ascii=False) + "\nBODY:\n" + body, compact=True,
                contract={"edits": [{"section_number": allowed[0], "content": "complete replacement prose", "story_events": [EVENT_EXAMPLE]}]})
            self._record_response(state, response, "event_revision")
            edits = response_payload.get("edits")
            if not isinstance(edits, list) or not edits:
                raise ValueError("Event revision must include affected sections")
            replacements, deltas = {}, {}
            from .formatting import normalize_draft_section
            for edit in edits:
                number = edit.get("section_number")
                if type(number) is not int or number not in allowed or number in replacements:
                    raise ValueError("Event revision attempted an unaffected/protected/duplicate section")
                content = edit.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("Empty event revision")
                replacements[number] = normalize_draft_section(content, number)
                deltas[str(number)] = edit.get("story_delta")
            if set(replacements) != set(allowed):
                raise ValueError("Every confirmed affected section must be addressed")
            # Semantic/source fingerprints must still match immediately before staging.
            if self._change_impact(state)["fingerprint"] != report["fingerprint"]:
                raise ValueError("Impact report became stale")
            state.input["event_revision_cache"] = {"fingerprint": report["fingerprint"],
                "replacements": replacements, "deltas": deltas,
                "story_events": {str(e["section_number"]): e.get("story_events") for e in edits}}
            store.save(state)
        checks = {str(row["section_number"]): row for row in report["sections"]}
        self._stage_revision(state, store, body, replacements, deltas, checks)
        state.input["event_change"]["completed"] = True
        state.input.pop("event_revision_cache", None)
        store.save(state)
        return True
