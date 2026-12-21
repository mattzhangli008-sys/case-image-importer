"""Explicit OCR → suggestion → validation → attach → write → readback."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from .adapters import AdapterError, OCRAdapter
from .ai import CONTEXT_SAFETY_TOKENS, FIELD_ROUTE_PROMPT, LLMClient, LLMError, compact_ocr, output_token_budget, suggestion_system_prompt
from .crf import FieldDependencyError, canonical_json, digest, field_index, normalize_fields, build_changes, required_fields_missing, same_value, validate_value, is_null_value
from .db import now
from .decisions import decide
from .reports import report_groups, reconcile_reports, numbered_lab_candidates
from .token_budget import estimate_text_tokens
from .write_plan import candidate_key, plan_write_batches


_MULTI_SELECT_TYPES = {"checkbox", "multiselect", "multi_select", "select-multiple", "select_multiple", "multiple_select", "select-multi"}
_LARGE_FORM_FIELD_THRESHOLD = 500
_PROMPT_VERSION = "crf-form-routing-v8-no-null-suggestions"
_SUGGEST_INVALID_OUTPUT_RETRIES = 3
_CASE_WRITE_LOCKS = [threading.RLock() for _ in range(64)]


class Pipeline:
    def __init__(self, repo, settings, business, render, update, audit):
        self.repo, self.s, self.business = repo, settings, business
        self.render, self.update, self.audit = render, update, audit

    def task(self, task_id):
        with self.repo.connection() as c:
            row = c.execute("SELECT t.*,f.path,f.disease_dir,f.patient_no,f.name FROM tasks t JOIN files f ON f.id=t.file_id WHERE t.id=?", (task_id,)).fetchone()
            members = c.execute("SELECT f.path FROM report_members m JOIN files f ON f.id=m.file_id WHERE m.task_id=? ORDER BY m.page", (task_id,)).fetchall() if row else []
        if not row:
            raise AdapterError("task_not_found", "任务不存在")
        task = dict(row)
        task["member_paths"] = [x["path"] for x in members] if members else [task["path"]]
        return task

    def render_task(self, task):
        paths = task.get("member_paths") or [task["path"]]
        source = tuple(Path(path) for path in paths) if len(paths) > 1 else Path(paths[0])
        return self.render(source)

    def stage(self, task_id, stage, **kwargs):
        self.update(task_id, stage, stage, **kwargs)
        self.repo.save_event("import.step", {"step": stage, "status": "started"}, task_id)

    def issue(self, task_id, code, payload=None, *, severity="warning"):
        payload = payload or {}
        candidate = payload.get("candidate", {})
        report_pages = (payload.get("report") or {}).get("pages", [])
        source_page = candidate.get("source_page") or payload.get("source_page") or payload.get("page") or (report_pages[0] if report_pages else None)
        with self.repo.connection() as c:
            cur = c.execute("INSERT INTO review_issues(task_id,issue_code,severity,form_code,field_id,source_page,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)", (task_id, code, severity, payload.get("form_code"), payload.get("field_id"), source_page, canonical_json(payload), now(), now()))
        self.repo.save_event("issue.created", {"issue_id": cur.lastrowid, "code": code}, task_id)
        return cur.lastrowid

    def store_snapshot(self, task_id, snapshot):
        stamp = now()
        catalog = normalize_fields(snapshot)
        with self.repo.connection() as c:
            previous = c.execute("SELECT payload_json FROM schema_snapshots WHERE disease_code=? ORDER BY fetched_at DESC,id DESC LIMIT 1", (snapshot["dr_code"],)).fetchone()
            # Keep the original source JSON immutable, while each download is
            # a distinct snapshot so version changes with identical hashes survive.
            c.execute("INSERT INTO schema_snapshot_reads(task_id,payload_json,read_at) VALUES(?,?,?)", (task_id, canonical_json(snapshot), stamp))
            c.execute("INSERT INTO schema_snapshots(disease_code,version_number,form_id,schema_hash,template_hash,dict_hash,snapshot_hash,payload_json,fetched_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(disease_code,snapshot_hash) DO UPDATE SET fetched_at=excluded.fetched_at", (snapshot["dr_code"], snapshot["version_number"], snapshot.get("form_id"), snapshot["schema_hash"], snapshot["template_hash"], snapshot["dict_hash"], snapshot["snapshot_hash"], canonical_json(snapshot), stamp))
            row = c.execute("SELECT id FROM schema_snapshots WHERE disease_code=? AND snapshot_hash=?", (snapshot["dr_code"], snapshot["snapshot_hash"])).fetchone()
            c.execute("UPDATE tasks SET schema_snapshot_id=?,schema_hash=?,schema_version=? WHERE id=?", (row["id"], snapshot["snapshot_hash"], snapshot["version_number"], task_id))
            task = c.execute("SELECT f.disease_dir FROM tasks t JOIN files f ON f.id=t.file_id WHERE t.id=?", (task_id,)).fetchone()
            cache = {"version": snapshot["version_number"], "fields": [{**{k: v for k, v in field.items() if k != "parent_definition"}, "id": field["field_id"]} for field in catalog]}
            c.execute("INSERT INTO templates(disease_name,disease_id,version,schema_json,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(disease_name,version) DO UPDATE SET schema_json=excluded.schema_json,updated_at=excluded.updated_at", (task[0], snapshot["dr_code"], snapshot["version_number"], canonical_json(cache), stamp))
        old = json.loads(previous["payload_json"]) if previous else None
        if old and old["snapshot_hash"] != snapshot["snapshot_hash"]:
            self.issue(task_id, "version_drift" if old["version_number"] == snapshot["version_number"] else "schema_changed", {"previous_version": old["version_number"], "version": snapshot["version_number"], "previous_hash": old["snapshot_hash"], "snapshot_hash": snapshot["snapshot_hash"], "resolved_by_rule": True})
        self.repo.save_event("schema.fetched", {"version_number": snapshot["version_number"], "snapshot_hash": snapshot["snapshot_hash"]}, task_id)

    def ai_run(self, task_id, client, phase, round_no, inputs):
        serialized = canonical_json(inputs)
        cacheable = phase in {"group_reports", "route_forms", "route_fields", "suggest"}
        with self.repo.connection() as c:
            cached = c.execute("SELECT id,output_json FROM ai_runs WHERE task_id=? AND phase=? AND round_no=? AND provider=? AND model=? AND prompt_version=? AND input_json=? AND status='completed' ORDER BY id DESC LIMIT 1", (task_id, phase, round_no, client.s.llm_provider, client.s.llm_model, _PROMPT_VERSION, serialized)).fetchone() if cacheable else None
            if cached:
                self.repo.save_event("ai." + phase + ".reused", {"run_id": cached["id"], "report": inputs.get("report")}, task_id)
                return json.loads(cached["output_json"])
            profile = stage_profile = __import__("app.ai", fromlist=["stage_profile"]).stage_profile(phase, (getattr(client.s, "llm_stage_profiles", None) or {}).get(phase))
            row = c.execute("INSERT INTO ai_runs(task_id,phase,round_no,provider,model,prompt_version,input_json,status,policy_version,stage_profile_json,cache_status,created_at) VALUES(?,?,?,?,?,?,?,'running',?,?,?,?)", (task_id, phase, round_no, client.s.llm_provider, client.s.llm_model, _PROMPT_VERSION, serialized, profile["policy_version"], canonical_json(profile), "miss", now()))
            run_id = row.lastrowid
        try:
            output = client.propose(phase, inputs)
            if phase == "group_reports":
                report_groups(output, inputs["ocr"]["pages"])
        except LLMError as exc:
            with self.repo.connection() as c:
                c.execute("UPDATE ai_runs SET status='failed',error_json=?,request_json=?,usage_json=?,elapsed_ms=?,finish_reason=?,endpoint_version=? WHERE id=?", (canonical_json({"code": exc.code, "message": str(exc)}), canonical_json(client.last_request or {}), canonical_json(client.last_usage or {}), client.last_elapsed_ms, client.last_finish_reason, getattr(client, "endpoint_version", None), run_id))
            raise
        with self.repo.connection() as c:
            c.execute("UPDATE ai_runs SET status='completed',output_json=?,request_json=?,usage_json=?,elapsed_ms=?,finish_reason=?,endpoint_version=? WHERE id=?", (canonical_json(output), canonical_json(client.last_request or {}), canonical_json(client.last_usage or {}), client.last_elapsed_ms, client.last_finish_reason, getattr(client, "endpoint_version", None), run_id))
        self.repo.save_event("ai." + phase + ".completed", {"run_id": run_id, "candidate_count": len(output.get("candidates", [])), "report": inputs.get("report"), "reports": inputs.get("reports"), "usage": client.last_usage}, task_id)
        return output

    def compact_field_catalog(self, snapshot):
        """Build a compact model catalog; full CRF metadata remains local for validation/writes."""
        fields = normalize_fields(snapshot)
        repeat_groups = list(dict.fromkeys(field["repeat_group"] for field in fields if field.get("repeat_group")))
        group_alias = {code: f"r{index}" for index, code in enumerate(repeat_groups, 1)}
        catalog = {}
        for field in fields:
            metadata = {
                "label": field["label"],
                "data_type": field.get("data_type") or field.get("type") or field.get("format") or "string",
            }
            if field.get("unit") not in (None, "", [], {}):
                metadata["unit"] = field["unit"]
            if field.get("options"):
                metadata["options"] = field["options"]
                if metadata["data_type"] == "enum":
                    metadata["multiple"] = str(field.get("show_type") or "").lower() in _MULTI_SELECT_TYPES
            if field.get("repeat_group"):
                metadata["repeat_group"] = group_alias[field["repeat_group"]]
            dependencies = field.get("depend_on")
            if dependencies not in (None, "", [], {}):
                metadata["depend_on"] = dependencies
            constraints = field.get("input_constrains") or field.get("input_constraints")
            if constraints not in (None, "", [], {}):
                metadata["constraints"] = constraints
            catalog[field["field_id"]] = metadata
        return catalog

    def compact_form_index(self, snapshot):
        """A compact, deduplicated label index for high-recall form routing."""
        normalized = normalize_fields(snapshot)
        forms = {}
        for field in normalized:
            code = field["form_code"]
            name = (field.get("form_path") or [field["label"]])[0]
            form = forms.setdefault(code, {"name": name, "fields": []})
            if field["label"] not in form["fields"]:
                form["fields"].append(field["label"])
        return forms

    def _input_budget(self, client):
        context = int(getattr(client.s, "llm_context_length", 262144))
        return context - output_token_budget(context) - min(CONTEXT_SAFETY_TOKENS, max(1024, context // 64))

    def suggest_batches(self, groups, pages, fields, current, snapshot, client, selected_forms_by_group=None):
        """Pack complete forms; route oversized forms through a lightweight field pass."""
        input_budget = self._input_budget(client)
        page_text = {page["page"]: page for page in pages}
        definitions = normalize_fields(snapshot)
        form_order = list(dict.fromkeys(field["form_code"] for field in definitions))
        definitions_by_form = {
            code: {field["field_id"]: field for field in definitions if field["form_code"] == code}
            for code in form_order
        }

        def make_inputs(units, field_catalogs=None, *, route=False):
            group_by_id = {unit["report"]["id"]: unit["report"] for unit in units}
            reports = list(group_by_id.values())
            selected_numbers = {number for report in reports for number in report["pages"]}
            selected = [page_text[number] for number in sorted(selected_numbers) if number in page_text]
            merged_fields = {}
            for unit in units:
                merged_fields.update(unit["fields"])
            if field_catalogs is not None:
                merged_fields = field_catalogs
            selected_ids = set(merged_fields)
            parent_groups = {definitions_by_form[unit["form_code"]][fid].get("repeat_group") for unit in units for fid in unit["fields"] if fid in definitions_by_form[unit["form_code"]]}
            parent_groups.discard(None)
            current_values = {key: value for key, value in current.get("values", {}).items() if key in selected_ids or key in parent_groups}
            inputs = {
                "ocr": compact_ocr({"pages": selected}),
                "fields": merged_fields,
                "schema": {k: snapshot[k] for k in ("version_number", "snapshot_hash")},
            }
            if not route:
                inputs["current_values"] = current_values
            if len(reports) == 1:
                inputs["report"] = reports[0]
            else:
                inputs["reports"] = sorted(reports, key=lambda report: report["pages"][0])
            return inputs

        def size(units, *, route=False, field_catalogs=None):
            inputs = make_inputs(units, field_catalogs, route=route)
            instruction = FIELD_ROUTE_PROMPT if route else suggestion_system_prompt("suggest", inputs)
            return estimate_text_tokens(instruction) + estimate_text_tokens(canonical_json(inputs))

        batches, pending = [], []

        def flush_pending():
            if pending:
                units = list(pending)
                batches.append((units, make_inputs(units), "suggest"))
                pending.clear()

        for report in groups:
            for form_code in form_order:
                if selected_forms_by_group is not None and form_code not in selected_forms_by_group.get(report["id"], form_order):
                    continue
                form_definitions = definitions_by_form[form_code]
                form_fields = {fid: fields[fid] for fid in form_definitions if fid in fields}
                if not form_fields:
                    continue
                unit = {"report": report, "form_code": form_code, "fields": form_fields}
                # This count is a routing trigger only. Never slice a form at
                # this threshold; the oversized form remains whole in route_fields.
                requires_route = len(form_fields) > _LARGE_FORM_FIELD_THRESHOLD or size([unit]) > input_budget
                if not requires_route:
                    if pending and size(pending + [unit]) > input_budget:
                        flush_pending()
                    pending.append(unit)
                    continue

                flush_pending()
                route_index = {}
                for fid, metadata in form_fields.items():
                    route_index[fid] = {key: value for key, value in metadata.items() if key in {"label", "data_type", "unit", "repeat_group", "multiple", "depend_on"}}
                route_inputs = make_inputs([unit], route_index, route=True)
                if size([unit], route=True, field_catalogs=route_index) > input_budget:
                    raise LLMError("ai_context_exceeded", f"表单 {form_code} 的轻量字段索引已超过模型上下文输入预算")
                batches.append(([unit], route_inputs, "route_fields"))

            # Keep each report as an independent evidence unit. Combining
            # reports can make one slow/empty request hide good candidates on
            # other pages and invites cross-report inference.
            flush_pending()
        return batches, input_budget

    def detail_batches(self, unit, selected_ids, pages, current, snapshot, client, input_budget):
        """Build detailed-value calls without splitting repeat groups."""
        fields = unit["fields"]
        definitions = {field["field_id"]: field for field in normalize_fields(snapshot) if field["form_code"] == unit["form_code"]}
        selected_ids = set(selected_ids)
        changed = True
        while changed:
            before = len(selected_ids)
            selected_groups = {definitions[fid].get("repeat_group") for fid in selected_ids if fid in definitions}
            selected_groups.discard(None)
            selected_ids.update(fid for fid, definition in definitions.items() if definition.get("repeat_group") in selected_groups)
            for fid in list(selected_ids):
                definition = definitions.get(fid, {})
                dependencies = definition.get("depend_on") or []
                if isinstance(dependencies, dict):
                    dependencies = [dependencies]
                for dependency in dependencies:
                    if isinstance(dependency, dict) and dependency.get("field_code") in definitions:
                        selected_ids.add(dependency["field_code"])
            changed = len(selected_ids) > before

        components = {}
        for fid in selected_ids:
            if fid not in fields:
                continue
            repeat_group = definitions[fid].get("repeat_group")
            key = "group:" + str(repeat_group) if repeat_group else "field:" + fid
            components.setdefault(key, {})[fid] = fields[fid]

        def make_work(catalog):
            detail_unit = {**unit, "fields": catalog}
            inputs = self.suggest_inputs([detail_unit], pages, current, snapshot)
            return {"mode": "suggest", "units": [detail_unit], "inputs": inputs}

        def count(catalog):
            return estimate_text_tokens(suggestion_system_prompt("suggest", self.suggest_inputs([{**unit, "fields": catalog}], pages, current, snapshot))) + estimate_text_tokens(canonical_json(self.suggest_inputs([{**unit, "fields": catalog}], pages, current, snapshot)))

        detail_work, pending = [], {}
        for component in components.values():
            combined = {**pending, **component}
            if pending and count(combined) > input_budget:
                detail_work.append(make_work(pending))
                pending = {}
                combined = dict(component)
            if count(combined) > input_budget:
                raise LLMError("ai_context_exceeded", "一个候选字段或重复组的完整选项目录超过模型上下文预算")
            pending = combined
        if pending:
            detail_work.append(make_work(pending))
        return [(item["units"], item["inputs"], "suggest") for item in detail_work]

    def route_forms(self, task_id, client, snapshot, pages, groups, form_index, all_form_codes):
        """Route reports independently; uncertain routing expands to all forms."""
        selected = {group["id"]: list(all_form_codes) for group in groups}
        if len(all_form_codes) <= 1:
            return selected
        context = int(getattr(client.s, "llm_context_length", 262144))
        budget = context - output_token_budget(context) - min(CONTEXT_SAFETY_TOKENS, max(1024, context // 64))
        page_text = {page["page"]: page for page in pages}
        from .ai import FORM_ROUTE_PROMPT
        for group in groups:
            report = {key: group[key] for key in ("id", "title", "pages", "uncertain")}
            inputs = {
                "ocr": compact_ocr({"pages": [page_text[number] for number in group["pages"] if number in page_text]}),
                "reports": [report],
                "form_index": form_index,
                "schema": {key: snapshot[key] for key in ("version_number", "snapshot_hash")},
            }
            if estimate_text_tokens(FORM_ROUTE_PROMPT) + estimate_text_tokens(canonical_json(inputs)) > budget:
                self.repo.save_event("forms.routing_fallback", {"reason": "light_index_exceeds_context", "form_count": len(all_form_codes), "report_id": group["id"]}, task_id)
                continue
            try:
                plan = self.ai_run(task_id, client, "route_forms", 0, inputs)
            except LLMError as exc:
                self.repo.save_event("forms.routing_fallback", {"reason": exc.code, "form_count": len(all_form_codes), "report_id": group["id"]}, task_id)
                continue

            routes = {item.get("report_id"): item for item in plan.get("routes", []) if isinstance(item, dict)}
            route = routes.get(group["id"])
            if not route or route.get("uncertain") or route.get("unresolved_evidence"):
                continue
            codes = route.get("form_codes") or []
            if any(code not in all_form_codes for code in codes) or not codes:
                continue
            selected[group["id"]] = list(dict.fromkeys(codes))
        self.repo.save_event("forms.routed", {"report_count": len(groups), "selected_form_counts": {key: len(value) for key, value in selected.items()}}, task_id)
        return selected

    def enrich_candidate_forms(self, proposal, fields):
        """Derive form IDs from authoritative field definitions when omitted by the model."""
        for candidate in proposal.get("candidates", []):
            definition = fields.get(candidate.get("field_id"))
            if definition:
                # Keep the model/source assertion separately. ``form_code`` is
                # the authoritative target field form and must not erase a
                # conflicting page assignment.
                if candidate.get("form_code"):
                    candidate.setdefault("source_form_code", candidate["form_code"])
                if candidate.get("form_code") and candidate["form_code"] != definition["form_code"]:
                    candidate["issue_codes"] = list(dict.fromkeys(candidate.get("issue_codes", []) + ["mapping_ambiguous"]))
                candidate["form_code"] = definition["form_code"]
            else:
                candidate["form_code"] = ""
        forms = list(dict.fromkeys(item.get("form_code") for item in proposal.get("candidates", []) if item.get("form_code")))
        proposal["primary_form_code"] = forms[0] if len(forms) == 1 and all(item.get("form_code") for item in proposal.get("candidates", [])) else None
        return proposal

    def suggest_inputs(self, units, pages, current, snapshot):
        page_text = {page["page"]: page for page in pages}
        reports_by_id = {unit["report"]["id"]: unit["report"] for unit in units}
        reports = list(reports_by_id.values())
        numbers = {number for report in reports for number in report["pages"]}
        selected_pages = [page_text[number] for number in sorted(numbers) if number in page_text]
        fields = {}
        for unit in units:
            fields.update(unit["fields"])
        selected_ids = set(fields)
        definitions = {field["field_id"]: field for field in normalize_fields(snapshot)}
        parents = {definitions[fid].get("repeat_group") for fid in selected_ids if fid in definitions}
        parents.discard(None)
        current_values = {key: value for key, value in current.get("values", {}).items() if key in selected_ids or key in parents}
        inputs = {
            "ocr": compact_ocr({"pages": selected_pages}),
            "fields": fields,
            "current_values": current_values,
            "schema": {key: snapshot[key] for key in ("version_number", "snapshot_hash")},
        }
        if len(reports) == 1:
            inputs["report"] = reports[0]
        else:
            inputs["reports"] = sorted(reports, key=lambda report: report["pages"][0])
        return inputs

    def evaluate_reports(self, task_id, client, snapshot, current, pages, groups):
        fields = field_index(snapshot)
        prompt_fields = self.compact_field_catalog(snapshot)
        form_index = self.compact_form_index(snapshot)
        all_form_codes = list(form_index)
        results_by_report = {group["id"]: {"group": group, "candidates": [], "issues": []} for group in groups}
        problems = []
        for group in groups:
            if group["uncertain"]:
                problems.append({"code": "report_group_ambiguous", "report": group, "message": "报告边界不确定，按当前分组尽可能录入，请复核"})
        selected_forms = self.route_forms(task_id, client, snapshot, pages, groups, form_index, all_form_codes)

        def run_batches(batches, *, allow_empty_retry=True):
            pending = list(batches)
            while pending:
                units, inputs, mode = pending.pop(0)
                selected_reports = inputs.get("reports", [inputs.get("report")])
                selected_reports = [report for report in selected_reports if report]
                if mode == "route_fields":
                    unit = units[0]
                    report = unit["report"]
                    self.stage(task_id, "ai_suggesting", ai_status="running")
                    try:
                        route = self.ai_run(task_id, client, "route_fields", 0, inputs)
                        permitted = set(unit["fields"])
                        returned_ids = route.get("field_ids", [])
                        selected_ids = list(dict.fromkeys(fid for fid in returned_ids if fid in permitted))
                        if route.get("unresolved_evidence") or not route.get("coverage_complete") or any(fid not in permitted for fid in returned_ids):
                            problems.append({"code": "field_route_incomplete", "report": report, "form_code": unit["form_code"], "message": "超大表单的轻量召回未能确认覆盖全部 OCR 证据，已扩大到整表单并按重复组/字段预算分批做完整选项匹配，保留人工复核提示"})
                            selected_ids = list(permitted)
                        if not selected_ids:
                            problems.append({"code": "field_route_empty", "report": report, "form_code": unit["form_code"], "message": "超大表单未召回可匹配字段；为避免截断或猜测字段，停止该表单的自动匹配并请人工复核"})
                            continue
                        pending[0:0] = self.detail_batches(unit, selected_ids, pages, current, snapshot, client, self._input_budget(client))
                    except LLMError as exc:
                        problems.append({"code": exc.code, "report": report, "form_code": unit["form_code"], "message": "超大表单字段召回或完整选项匹配失败，请人工复核: " + str(exc)})
                    continue

                self.stage(task_id, "ai_suggesting", ai_status="running")
                try:
                    first = None
                    output_error = None
                    # A malformed candidate response is a model-format failure,
                    # so retry the same batch with an explicit contract reminder
                    # before surfacing a page-level review issue.
                    for attempt in range(_SUGGEST_INVALID_OUTPUT_RETRIES + 1):
                        attempt_inputs = inputs if attempt == 0 else {
                            **inputs,
                            "retry_instruction": "invalid_output",
                            "retry_attempt": attempt,
                        }
                        try:
                            first = self.ai_run(task_id, client, "suggest", attempt, attempt_inputs)
                            output_error = None
                            break
                        except LLMError as exc:
                            if exc.code != "ai_output_invalid" or attempt >= _SUGGEST_INVALID_OUTPUT_RETRIES:
                                output_error = exc
                                break
                            self.repo.save_event("ai.suggest.invalid_output_retry", {"attempt": attempt + 1, "max_retries": _SUGGEST_INVALID_OUTPUT_RETRIES, "message": str(exc), "report": selected_reports}, task_id)
                    if output_error:
                        raise output_error
                    def has_valid_value(proposal):
                        valid = any(
                            candidate.get("field_id") in fields
                            and validate_value(fields[candidate["field_id"]], candidate.get("proposed_value"))[1] is None
                            for candidate in proposal.get("candidates", [])
                        )
                        return valid
                    if not has_valid_value(first) and allow_empty_retry:
                        retry_inputs = {**inputs, "retry_instruction": "invalid_candidates" if first.get("candidates") else True}
                        try:
                            retried = self.ai_run(task_id, client, "suggest", 1, retry_inputs)
                        except LLMError as retry_error:
                            # The first response is still a valid no-match result.
                            # A malformed optional retry must not erase that result
                            # or mark the whole suggestion batch as if it failed.
                            for report in selected_reports:
                                problems.append({
                                    "code": retry_error.code,
                                    "report": report,
                                    "message": "首轮建议已成功，但没有识别到候选；空候选复核调用失败，已保留首轮结果: " + str(retry_error),
                                })
                        else:
                            if has_valid_value(retried):
                                first = {**retried, "issues": list(dict.fromkeys(first.get("issues", []) + retried.get("issues", [])))}
                            else:
                                first = {**first, "issues": list(dict.fromkeys(first.get("issues", []) + retried.get("issues", [])))}
                    first = self.enrich_candidate_forms(first, fields)
                    report_for_page = {number: report for report in selected_reports for number in report["pages"]}
                    allowed_fields_by_report = {}
                    for unit in units:
                        allowed_fields_by_report.setdefault(unit["report"]["id"], set()).update(unit["fields"])
                    for candidate in first.get("candidates", []):
                        report = report_for_page.get(candidate.get("source_page"))
                        target = results_by_report.get(report["id"]) if report else None
                        if target:
                            if candidate.get("field_id") not in allowed_fields_by_report.get(report["id"], set()):
                                problems.append({"code": "mapping_ambiguous", "report": report, "field_id": candidate.get("field_id"), "message": "模型返回的字段不在本次选中的完整表单或候选字段目录中，已拒绝该候选"})
                                continue
                            target["candidates"].append(candidate)
                    for report in selected_reports:
                        target = results_by_report.get(report["id"])
                        if target:
                            target["issues"].extend(first.get("issues", []))
                    self.repo.save_event("ai.suggest.batch_completed", {"report_count": len(selected_reports), "page_count": sum(len(x["pages"]) for x in selected_reports), "input_budget": self._input_budget(client), "input_estimated_tokens": estimate_text_tokens(canonical_json(inputs)), "input_characters": len(canonical_json(inputs)), "field_count": len(inputs.get("fields", {})), "candidate_count": len(first.get("candidates", [])), "usage": client.last_usage}, task_id)
                except LLMError as exc:
                    split_batches = []
                    if exc.code in {"ai_output_truncated", "ai_request_timeout"}:
                        if len(units) > 1:
                            midpoint = len(units) // 2
                            for subset in (units[:midpoint], units[midpoint:]):
                                split_batches.append((subset, self.suggest_inputs(subset, pages, current, snapshot), "suggest"))
                        elif len(units[0]["report"]["pages"]) > 1:
                            report = units[0]["report"]
                            mid = len(report["pages"]) // 2
                            for part_pages in (report["pages"][:mid], report["pages"][mid:]):
                                part = {**units[0], "report": {**report, "pages": part_pages}}
                                split_batches.append(([part], self.suggest_inputs([part], pages, current, snapshot), "suggest"))
                    if split_batches:
                        pending[0:0] = split_batches
                        self.repo.save_event("ai.suggest.batch_split", {"reason": exc.code, "previous_form_count": len(units), "retry_batch_count": len(split_batches)}, task_id)
                        continue
                    for report in selected_reports:
                        group = results_by_report.get(report["id"], {}).get("group", report)
                        problems.append({"code": exc.code, "report": group, "message": "本批完整表单未获得有效建议，其余批次继续处理: " + str(exc)})
                        self.repo.save_event("report.failed", {"report": report, "code": exc.code, "message": str(exc)}, task_id)

        def plan_and_run(selected_groups):
            for group in selected_groups:
                try:
                    batches, _ = self.suggest_batches([group], pages, prompt_fields, current, snapshot, client, selected_forms)
                except LLMError as exc:
                    problems.append({"code": exc.code, "report": group, "message": "此报告超出匹配预算，其余报告继续处理: " + str(exc)})
                    self.repo.save_event("report.failed", {"report": group, "code": exc.code}, task_id)
                    continue
                run_batches(batches)

        plan_and_run(groups)

        # A confident but empty first route may have missed the right form.
        # Widen only those reports to all complete forms, once.
        fallback_groups = [group for group in groups if not results_by_report[group["id"]]["candidates"] and set(selected_forms.get(group["id"], [])) != set(all_form_codes)]
        if fallback_groups:
            for group in fallback_groups:
                selected_forms[group["id"]] = list(all_form_codes)
            self.repo.save_event("forms.routing_fallback", {"reason": "selected_forms_returned_no_candidates", "report_count": len(fallback_groups)}, task_id)
            plan_and_run(fallback_groups)

        for group in groups:
            accumulated = results_by_report[group["id"]]
            if any(
                item.get("field_id") in fields
                and validate_value(fields[item["field_id"]], item.get("proposed_value"))[1] is None
                for item in accumulated["candidates"]
            ):
                continue
            selected_pages = [page for page in pages if page["page"] in group["pages"]]
            recovered = numbered_lab_candidates(fields, selected_pages)
            if recovered:
                accumulated["candidates"].extend(recovered)
                self.repo.save_event("report.lab_values_recovered", {
                    "report": group, "field_ids": [item["field_id"] for item in recovered],
                }, task_id)

        reports_with_issues = {
            report.get("id")
            for problem in problems
            for report in [problem.get("report")]
            if isinstance(report, dict) and report.get("id")
        }
        for group in groups:
            accumulated = results_by_report[group["id"]]
            # An empty result is valid: scanned pages may contain no CRF data
            # that can be imported. Only surface actual routing/model failures.
            selected = [page for page in pages if page["page"] in group["pages"]]
            # An oversized report can be detailed in several field batches.
            # Collapse repeated, agreeing field proposals from those batches;
            # keep genuine disagreements so decide() can flag them.
            candidates_by_field = {}
            for candidate in accumulated["candidates"]:
                candidates_by_field.setdefault(candidate["field_id"], []).append(candidate)
            candidates = []
            for code, items in candidates_by_field.items():
                field = fields[code]
                converted = [validate_value(field, item.get("proposed_value")) for item in items]
                if all(not error for _, error in converted) and all(
                    same_value(field, converted[0][0], value)
                    for value, _ in converted[1:]
                ):
                    candidates.append(max(items, key=lambda item: (item.get("confidence", 0), item.get("source_page") or 0)))
                else:
                    candidates.extend(items)
            proposal = {"primary_form_code": None, "candidates": candidates, "issues": list(dict.fromkeys(accumulated["issues"]))}
            # Source form comes from the persisted page assignment, never from
            # the field candidate itself. An unresolved assignment is carried
            # through as None and blocks automatic cross-form use.
            with self.repo.connection() as c:
                assignment_rows = c.execute("SELECT page,form_code,form_category,temporal_phase,certainty FROM page_form_assignments WHERE task_id=? AND version=(SELECT MAX(version) FROM page_form_assignments p2 WHERE p2.task_id=page_form_assignments.task_id AND p2.page=page_form_assignments.page)", (task_id,)).fetchall()
                examination_rows = c.execute("SELECT id,examination_key,form_code,status FROM examinations WHERE task_id=?", (task_id,)).fetchall()
                image_rows = c.execute("SELECT id,page FROM task_images WHERE task_id=?", (task_id,)).fetchall()
            assignments = {row["page"]: dict(row) for row in assignment_rows}
            image_ids = {row["page"]: row["id"] for row in image_rows}
            examinations = [dict(row) for row in examination_rows if str(row["examination_key"]).startswith(str(group.get("id")) + "|")]
            for candidate in proposal["candidates"]:
                assignment = assignments.get(candidate.get("source_page"))
                if assignment:
                    candidate["image_id"] = image_ids.get(candidate.get("source_page"))
                    candidate["source_form_code"] = assignment.get("form_code")
                    candidate["source_form_category"] = assignment.get("form_category")
                    candidate["source_temporal_phase"] = assignment.get("temporal_phase")
                    if assignment.get("certainty") != "determined":
                        candidate.setdefault("issue_codes", []).append("page_form_unresolved")
                    matching_exam = next((item for item in examinations if item.get("form_code") in {None, assignment.get("form_code")} ), None)
                    if matching_exam:
                        candidate["examination_id"] = matching_exam["id"]
            problems.extend(self.review_cross_form_candidates(task_id, client, proposal["candidates"]))
            forms = list(dict.fromkeys(x.get("form_code") for x in proposal["candidates"] if x.get("form_code")))
            if len(forms) == 1:
                proposal["primary_form_code"] = forms[0]
            accepted, issues = decide(snapshot, current, proposal, threshold=self.s.confidence_threshold, pages={p["page"]: p["text"] for p in selected})
            for problem in issues:
                problem["report"] = group
                if problem.get("candidate"):
                    problem["candidate"]["report_id"] = group["id"]
            results_by_report[group["id"]]["accepted"] = accepted
            problems.extend(issues)
        results = [(group, {"candidates": results_by_report[group["id"]]["candidates"]}, results_by_report[group["id"]].get("accepted", [])) for group in groups]
        # Finish independent groups and retain their AI results for retry; any
        # report that failed suggestion leaves a page-visible issue while the
        # usable candidates from other reports proceed to writing.
        final, conflicts = reconcile_reports(fields, results)
        self.update(task_id, "ai_suggesting", "ai_suggesting", ai_status="completed")
        return final, problems + conflicts

    def match_page_forms(self, task_id, client, snapshot, pages):
        """Assign every frozen page to the live CRF before extraction.

        A one-form CRF is deterministic. Multi-form pages use the dedicated
        matching stage and remain unresolved when the model or evidence cannot
        select exactly one legal form.
        """
        from .ai import LLMError
        forms = self.compact_form_index(snapshot)
        codes = list(forms)
        definitions = field_index(snapshot)
        self.stage(task_id, "page_form_matching", ai_status="running")
        assignments = []
        for page in pages:
            text = page.get("text") or ""
            assignment = {"form_code": None, "form_name": None, "form_category": None,
                          "temporal_phase": None, "certainty": "unresolved", "evidence": [],
                          "excluded_form_codes": [], "reason": ""}
            if len(codes) == 1:
                assignment.update({"form_code": codes[0], "form_name": forms[codes[0]].get("name"), "certainty": "determined", "evidence": [text[:240]] if text else []})
            else:
                try:
                    result = self.ai_run(task_id, client, "page_form_matching", page["page"], {
                        "image_id": str(page.get("image_id") or page["page"]),
                        "page": page["page"], "ocr_text": text[:12000], "form_index": forms,
                        "schema": {"version_number": snapshot["version_number"], "snapshot_hash": snapshot["snapshot_hash"]},
                    })
                    if result.get("form_code") in forms and result.get("certainty") == "determined":
                        assignment = result
                    else:
                        assignment = {**assignment, **{key: result.get(key) for key in assignment if key in result}, "reason": result.get("reason", "")}
                except LLMError as exc:
                    assignment["reason"] = exc.code
                    self.repo.save_event("page_form_matching.failed", {"page": page["page"], "code": exc.code}, task_id)
            # Never persist a model-created ID or an invalid confidence state.
            if assignment.get("form_code") not in forms:
                assignment["form_code"] = None
                assignment["form_name"] = None
                assignment["certainty"] = "unresolved"
            if assignment.get("form_code") and any(token in text for token in ("术前", "术后", "治疗前", "治疗后", "手术前", "手术后")):
                try:
                    temporal = self.ai_run(task_id, client, "temporal_matching", page["page"], {"page": page["page"], "ocr_text": text[:12000], "form_code": assignment["form_code"], "evidence": assignment.get("evidence", [])})
                    if temporal.get("certain") and temporal.get("temporal_phase") in {"before", "after"}:
                        assignment["temporal_phase"] = temporal["temporal_phase"]
                        assignment["evidence"] = list(dict.fromkeys(list(assignment.get("evidence", [])) + list(temporal.get("evidence", []))))
                    elif temporal.get("temporal_phase") == "unknown":
                        assignment["temporal_phase"] = None
                except LLMError:
                    assignment["temporal_phase"] = None
            self.repo.save_page_assignment(task_id, page["page"], assignment, snapshot_hash=snapshot.get("snapshot_hash"))
            assignments.append(assignment)
        self.update(task_id, "page_form_matching", "page_form_matching", ai_status="completed")
        self.repo.save_event("page_form_matching.completed", {"page_count": len(assignments), "unresolved": sum(x.get("certainty") == "unresolved" for x in assignments)}, task_id)
        return assignments

    def persist_examinations(self, task_id, groups, assignments):
        """Create stable, conservative examination instances for each report."""
        by_page = {item.get("page"): item for item in assignments}
        output = []
        for group in groups:
            pages = group.get("pages", [])
            forms = sorted({by_page.get(page, {}).get("form_code") for page in pages if by_page.get(page, {}).get("form_code")})
            if not forms:
                forms = [None]
            for form_code in forms:
                key = f"{group.get('id')}|{form_code or 'unresolved'}"
                examination = {"form_code": form_code, "examination_key": key, "status": "determined" if form_code else "unresolved", "evidence": {"pages": pages, "report_id": group.get("id")}}
                examination_id = self.repo.save_examination(task_id, examination)
                examination["id"] = examination_id
                output.append(examination)
        return output

    def review_cross_form_candidates(self, task_id, client, candidates):
        """Run the dedicated reviewer only for explicitly eligible candidates."""
        from .decisions import EXAMINATION_CATEGORIES
        eligible = []
        blocked = []
        for index, candidate in enumerate(candidates):
            candidate_id = str(candidate.get("candidate_id") or f"candidate-{index + 1}")
            candidate["candidate_id"] = candidate_id
            source = candidate.get("source_form_code")
            target = candidate.get("form_code")
            if not source or not target or source == target:
                continue
            source_category = str(candidate.get("source_form_category") or "").lower()
            target_category = str(candidate.get("target_form_category") or "").lower()
            if source_category in EXAMINATION_CATEGORIES or target_category in EXAMINATION_CATEGORIES or candidate.get("source_temporal_phase") or candidate.get("temporal_phase"):
                blocked.append({"code": "cross_form_forbidden", "candidate": candidate, "write_blocked": True})
                continue
            eligible.append(candidate)
        for offset in range(0, len(eligible), 8):
            batch = eligible[offset:offset + 8]
            input_payload = {"target_field": {"field_id": batch[0].get("field_id") if batch else None}, "candidates": batch}
            try:
                output = self.ai_run(task_id, client, "cross_form_review", offset // 8, input_payload)
            except LLMError as exc:
                blocked.extend({"code": exc.code, "candidate": item, "write_blocked": True} for item in batch)
                continue
            allowed_ids = set(output.get("candidate_ids", [])) if output.get("decision") == "allow" and output.get("evidence_ids") else set()
            self.repo.save_cross_form_review(task_id, str(input_payload["target_field"].get("field_id")), [item.get("candidate_id") for item in batch], input_payload, output, output.get("decision", "review"), getattr(client.s, "llm_policy_version", "qwen4-stages-v1"))
            for item in batch:
                if output.get("decision") == "allow" and item["candidate_id"] in allowed_ids:
                    item["cross_form_review_decision"] = "allow"
                    item["cross_form_review_candidate_id"] = item["candidate_id"]
                else:
                    blocked.append({"code": "cross_form_review_required", "candidate": item, "write_blocked": False})
        return blocked

    def current_occurrences(self, task_id, allow_unverified=False):
        with self.repo.connection() as c:
            rows = c.execute("SELECT occurrences_json,status FROM write_batches WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        if not allow_unverified and any(x["status"] not in {"verified", "superseded"} for x in rows):
            raise AdapterError("write_state_uncertain", "此任务存在未核验写入，请先检查回读差异，禁止自动重复追加")
        positions = {}
        for row in rows:
            positions.update(json.loads(row["occurrences_json"]))
        return positions

    @staticmethod
    def candidate_actual(fields, item, current, positions):
        field = fields.get(item["field_id"], {})
        parent = field.get("repeat_group")
        if not parent:
            return current.get("values", {}).get(item["field_id"])
        key = parent + "#" + item["report_id"] if item.get("report_id") else parent
        index = positions.get(key, -1)
        rows = current.get("values", {}).get(parent)
        if not isinstance(rows, list) or not 0 <= index < len(rows) or not isinstance(rows[index], dict):
            return None
        return rows[index].get(item["field_id"])

    @classmethod
    def candidate_persisted(cls, fields, item, current, positions):
        field = fields.get(item["field_id"])
        if not field:
            return False
        expected, error = validate_value(field, item.get("final_value"))
        return not error and same_value(field, expected, cls.candidate_actual(fields, item, current, positions))

    def verified_field_count(self, task_id):
        with self.repo.connection() as c:
            return c.execute("SELECT count(*) FROM field_candidates WHERE task_id=? AND decision='verified'", (task_id,)).fetchone()[0]

    def mark_candidates_verified(self, task_id, fields, items, actual, positions):
        with self.repo.connection() as c:
            for item in items:
                row = c.execute("SELECT id,final_value_json FROM field_candidates WHERE task_id=? AND field_id=? AND report_id=?", (task_id, *candidate_key(item))).fetchone()
                # A historical batch must not verify a newer, different proposal.
                if not row or row["final_value_json"] is None:
                    continue
                value, error = validate_value(fields[item["field_id"]], json.loads(row["final_value_json"]))
                if error or not same_value(fields[item["field_id"]], item["final_value"], value):
                    continue
                got = self.candidate_actual(fields, item, actual, positions)
                c.execute("UPDATE field_candidates SET decision='verified',actual_value_json=? WHERE id=?", (canonical_json(got), row["id"]))

    def save_verified(self, task_id, project, snapshot, current, final, operator="auto"):
        if getattr(self.s, "execution_mode", "write") != "write" and operator == "auto":
            raise AdapterError("analyze_mode_write_blocked", "analyze 模式禁止调用病例写入接口")
        task = self.task(task_id)
        lock = _CASE_WRITE_LOCKS[hash((task.get("disease_id"), task["case_id"] or task_id)) % len(_CASE_WRITE_LOCKS)]
        with lock:
            return self._save_serial_batches(task_id, project, snapshot, current, final, operator)

    def _save_serial_batches(self, task_id, project, snapshot, current, final, operator="auto"):
        """Read, write and verify one report/form at a time, serially."""
        fields = field_index(snapshot)
        batches = plan_write_batches(fields, final)
        task = self.task(task_id)
        known = {}
        with self.repo.connection() as c:
            for row in c.execute("SELECT candidates_json FROM write_batches WHERE task_id=? AND status='verified' ORDER BY id", (task_id,)):
                for item in json.loads(row["candidates_json"]):
                    known[candidate_key(item)] = item
            # Also support verified candidates written by pre-batch versions.
            for row in c.execute("SELECT proposal_json,final_value_json FROM field_candidates WHERE task_id=? AND decision='verified'", (task_id,)):
                item = json.loads(row["proposal_json"] or "{}")
                if item.get("field_id") and row["final_value_json"] is not None:
                    known[candidate_key(item)] = {**item, "final_value": json.loads(row["final_value_json"])}
        self.repo.save_event("write.planned", {"batch_count": len(batches), "candidate_count": len(final)}, task_id)
        self.stage(task_id, "planning_write", write_status="planned", verify_status="pending")
        written, completed = [], 0
        try:
            for number, batch in enumerate(batches, 1):
                current = self.business.current_case(task["case_id"], project, strict=True)
                positions = self.current_occurrences(task_id, allow_unverified=operator != "auto")
                pending, skipped = [], []
                for item in batch:
                    prior = known.get(candidate_key(item))
                    expected, error = validate_value(fields.get(item["field_id"], {}), item.get("final_value"))
                    if prior and item["field_id"] in fields and not error and same_value(fields[item["field_id"]], expected, prior["final_value"]):
                        if self.candidate_persisted(fields, item, current, positions):
                            skipped.append({**item, "final_value": expected})
                        elif operator == "retry":
                            got = self.candidate_actual(fields, item, current, positions)
                            with self.repo.connection() as c:
                                c.execute("UPDATE field_candidates SET decision='conflict',actual_value_json=? WHERE task_id=? AND field_id=? AND report_id=?", (canonical_json(got), task_id, *candidate_key(item)))
                            raise AdapterError("conflict", "已核验字段的当前值已改变，停止重试，请先复核: " + item["field_id"])
                        else:
                            pending.append(item)
                    else:
                        pending.append(item)
                self.mark_candidates_verified(task_id, fields, skipped, current, positions)
                self.repo.save_event("write.batch.started", {"number": number, "total": len(batches), "candidate_count": len(pending), "reused_count": len(skipped)}, task_id)
                if pending:
                    changed = self._save_batch_verified(task_id, project, snapshot, current, pending, operator)
                    written.extend(key for key in changed if key not in written)
                completed += 1
                self.repo.save_event("write.batch.completed", {"number": number, "total": len(batches), "verified_field_count": self.verified_field_count(task_id)}, task_id)
                if number < len(batches) and self.verified_field_count(task_id):
                    self.update(task_id, "importing", "importing", write_status="partial", verify_status="partial", imported_field_count=self.verified_field_count(task_id))
            if operator != "auto":
                # Previously interrupted requests may now be known to have
                # persisted. Recheck them rather than blindly clearing them.
                with self.repo.connection() as c:
                    unresolved = c.execute("SELECT count(*) FROM write_batches WHERE task_id=? AND status NOT IN ('verified','superseded')", (task_id,)).fetchone()[0]
                if unresolved:
                    self.recheck(task_id, finish=False)
        except (AdapterError, ValueError) as exc:
            count = self.verified_field_count(task_id)
            task_state = self.task(task_id)
            progress = {"write_status": "partial", "verify_status": "failed" if task_state.get("verify_status") == "failed" else "partial"} if count else {}
            if getattr(exc, "code", None) == "conflict":
                progress["verify_status"] = "failed"
                if not count:
                    progress["write_status"] = "conflict"
            self.update(task_id, task_state["status"], task_state["stage"], imported_field_count=count, **progress)
            self.repo.save_event("write.interrupted", {"completed_batches": completed, "total_batches": len(batches), "verified_field_count": count, "code": getattr(exc, "code", "schema_invalid")}, task_id)
            raise
        count = self.verified_field_count(task_id)
        if count:
            self.update(task_id, "verifying", "verifying", write_status="verified", verify_status="verified", imported_field_count=count)
        return written

    def _save_batch_verified(self, task_id, project, snapshot, current, final, operator="auto"):
        fields = field_index(snapshot)
        task = self.task(task_id)
        normalized = []
        with self.repo.connection() as c:
            blocked_pages = {row[0] for row in c.execute("SELECT source_page FROM review_issues WHERE task_id=? AND issue_code='ocr_table_alignment_uncertain' AND status='open'", (task_id,)).fetchall() if row[0] is not None}
        def mark_skipped(item):
            with self.repo.connection() as c:
                c.execute("UPDATE field_candidates SET decision='skipped' WHERE task_id=? AND field_id=? AND report_id=? AND decision IN ('validated','unverified')",
                          (task_id, item.get("field_id"), item.get("report_id") or ""))
        for item in final:
            if item.get("source_page") in blocked_pages and operator in {"auto", "retry"}:
                self.issue(task_id, "ocr_table_alignment_uncertain", {"field_id": item.get("field_id"), "candidate": item, "write_blocked": True, "message": "来源图片表格结构待复核，候选未进入写入"})
                mark_skipped(item)
                continue
            if is_null_value(item.get("final_value")):
                self.issue(task_id, "value_empty", {"field_id": item.get("field_id"), "candidate": item, "write_skipped": True, "message": "最终候选值为 null，该候选已跳过，不录入"})
                mark_skipped(item)
                continue
            definition = fields.get(item.get("field_id"))
            if not definition:
                self.issue(task_id, "mapping_ambiguous", {"field_id": item.get("field_id"), "write_blocked": True, "message": "写入前字段已不在当前 CRF 中，该字段未提交"})
                mark_skipped(item)
                continue
            value, error = validate_value(definition, item.get("final_value"))
            if error:
                reason = "候选值无法匹配字段的允许选项" if error == "enum_unmapped" else "候选值不符合字段类型、单位或取值约束"
                self.issue(task_id, error, {"field_id": item["field_id"], "form_code": definition["form_code"], "candidate": item, "write_blocked": True, "message": reason + "，该字段未提交"})
                mark_skipped(item)
                continue
            normalized.append({**item, "final_value": value, "repeat_group": definition.get("repeat_group")})
        occurrences = self.current_occurrences(task_id, allow_unverified=operator != "auto")
        protected = []
        writable = []
        for item in normalized:
            definition = fields[item["field_id"]]
            source_form = item.get("source_form_code") if "source_form_code" in item else definition.get("form_code")
            if "source_form_code" in item and source_form != definition.get("form_code") and item.get("cross_form_review_decision") != "allow":
                self.issue(task_id, "cross_form_forbidden", {"field_id": item["field_id"], "candidate": item, "write_blocked": True, "message": "来源子表单与目标字段不一致，写入前复验拦截"})
                continue
            current_value = self.candidate_actual(fields, item, current, occurrences)
            if operator in {"auto", "retry"} and not item.get("repeat_group") and current_value not in (None, "", [], {}) and not same_value(definition, item["final_value"], current_value):
                self.issue(task_id, "existing_nonempty_protected", {"field_id": item["field_id"], "candidate": item, "original": current_value, "proposed_value": item["final_value"], "write_blocked": True, "message": "已有非空值受到保护，写入前复验拦截"})
                continue
            if operator in {"auto", "retry"} and item.get("repeat_group") and current_value not in (None, "", [], {}) and not same_value(definition, item["final_value"], current_value):
                protected.append(item)
                self.issue(task_id, "existing_nonempty_protected", {"field_id": item["field_id"], "candidate": item, "original": current_value, "proposed_value": item["final_value"], "write_blocked": True, "message": "重复记录已有非空值，自动流程不会覆盖"})
                continue
            writable.append(item)
        normalized = writable
        if not normalized and protected:
            raise AdapterError("write_validation_blocked", "已有非空重复字段受到保护，未执行写入")
        final = [item for item in normalized if not item["repeat_group"]]
        rows = {}
        for item in normalized:
            if item["repeat_group"]:
                rows.setdefault((item["repeat_group"], item.get("report_id") or ""), []).append(item)
        for (parent, report_id), grouped in rows.items():
            try:
                build_changes(fields, final + grouped, current, occurrences, check_dependencies=False)
            except ValueError as exc:
                if operator not in {"auto", "retry"}:
                    raise
                self.issue(task_id, "group_instance_invalid", {"group": parent, "report_id": report_id, "write_blocked": True, "message": str(exc) + "，该重复组未提交"})
                for item in grouped:
                    mark_skipped(item)
            else:
                final.extend(grouped)
        while final:
            try:
                changes, positions = build_changes(fields, final, current, occurrences)
                break
            except FieldDependencyError as exc:
                if operator not in {"auto", "retry"}:
                    raise
                item = exc.candidate
                self.issue(task_id, "field_dependency_invalid", {
                    "field_id": item["field_id"], "form_code": item["form_code"],
                    "candidate": item, "write_blocked": True, "message": str(exc) + "，该字段未提交",
                })
                mark_skipped(item)
                final.remove(item)
        else:
            if operator not in {"auto", "retry"}:
                raise AdapterError("nothing_to_write", "没有通过写入前校验的字段")
            # A rejected batch must not stop later valid batches on a retry.
            # Each rejected field/group already has its own review issue.
            return []
        if not changes:
            return []
        if operator == "auto":
            remaining = {}
            for item in final:
                if item["repeat_group"]:
                    remaining.setdefault((item["repeat_group"], item.get("report_id") or ""), item)
            for (parent, report_id), item in remaining.items():
                occurrence_key = parent + "#" + report_id if report_id else parent
                row = changes[parent][positions[occurrence_key]]
                for missing in required_fields_missing(fields[item["field_id"]]["parent_definition"], row):
                    self.issue(task_id, "required_field_missing", {
                        "group": parent, "report_id": report_id, "field_id": missing,
                        "candidate": {"source_page": item.get("source_page")},
                        "message": "重复表单存在缺失的必填字段，已尽可能写入本行其他有效字段，请人工补齐",
                    })
        if str(current.get("case_status")) not in {"1", "2"}:
            raise AdapterError("case_status_unknown", "未能读取病例提交状态，已停止字段写入")
        # Refresh all structures, including hashes, before every write.
        latest = self.business.crf_snapshot(project)
        normalize_fields(latest)
        if (latest["snapshot_hash"], latest["version_number"], latest.get("form_id")) != (snapshot["snapshot_hash"], snapshot["version_number"], snapshot.get("form_id")):
            raise AdapterError("schema_changed", "写入前 CRF 版本或结构已改变，请重新判断")
        stamp = now()
        old_values = {key: current.get("values", {}).get(key) for key in changes if key in current.get("values", {})}
        with self.repo.connection() as c:
            batch = c.execute("INSERT INTO write_batches(task_id,payload_json,occurrences_json,candidates_json,old_values_json,case_status_before,status,created_at,updated_at) VALUES(?,?,?,?,?,?,'prepared',?,?)", (task_id, canonical_json(changes), canonical_json(positions), canonical_json(final), canonical_json(old_values), str(current["case_status"]), stamp, stamp)).lastrowid
            for item in final:
                c.execute("""INSERT INTO field_candidates(task_id,field_id,report_id,form_code,field_label,proposal_json,final_value_json,normalized_value,confidence,source_page,source_text,decision)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,'validated') ON CONFLICT(task_id,field_id,report_id) DO UPDATE SET form_code=excluded.form_code,field_label=excluded.field_label,proposal_json=excluded.proposal_json,final_value_json=excluded.final_value_json,normalized_value=excluded.normalized_value,decision='validated',actual_value_json=NULL""",
                    (task_id, item["field_id"], item.get("report_id") or "", item["form_code"], item.get("field_label") or item["field_id"], canonical_json(item), canonical_json(item["final_value"]), canonical_json(item["final_value"]), item.get("confidence"), item.get("source_page"), item.get("source_text")))
        self.audit(task_id, "case.update.requested", current.get("values"), changes, operator)
        self.stage(task_id, "importing", write_status="writing", verify_status="pending", imported_field_count=self.verified_field_count(task_id))
        batch_key = digest([task["idempotency_key"], snapshot["snapshot_hash"], changes])
        self.business.save(task["case_id"], changes, current.get("version"), batch_key, project, task["patient_no"], case_status=current["case_status"])
        with self.repo.connection() as c:
            c.execute("UPDATE write_batches SET status='accepted',updated_at=? WHERE id=?", (now(), batch))
        self.repo.save_event("case.update.accepted", {"batch_id": batch, "field_ids": list(changes)}, task_id)
        self.stage(task_id, "verifying", write_status="accepted", verify_status="checking")
        actual = self.business.current_case(task["case_id"], project, strict=True)
        mismatches = []
        for code, expected in changes.items():
            if code in fields:
                valid = same_value(fields[code], expected, actual.get("values", {}).get(code))
            else:
                actual_rows = actual.get("values", {}).get(code)
                valid = isinstance(actual_rows, list) and len(actual_rows) == len(expected)
                if valid:
                    for row_index, expected_row in enumerate(expected):
                        if not isinstance(actual_rows[row_index], dict):
                            valid = False
                            break
                        for child, value in expected_row.items():
                            got = actual_rows[row_index].get(child)
                            if not (same_value(fields[child], value, got) if child in fields else value == got):
                                valid = False
            if not valid:
                mismatches.append(code)
        if str(actual.get("case_status")) != str(current["case_status"]):
            mismatches.append("case_status")
        with self.repo.connection() as c:
            c.execute("UPDATE write_batches SET status=?,actual_json=?,updated_at=? WHERE id=?", ("unverified" if mismatches else "verified", canonical_json(actual), now(), batch))
            for item in final:
                value = actual.get("values", {}).get(item["field_id"])
                if item.get("repeat_group"):
                    parent = item["repeat_group"]
                    rows = actual.get("values", {}).get(parent, [])
                    report_id = item.get("report_id") or ""
                    position = positions.get(parent + "#" + report_id if report_id else parent, -1)
                    value = rows[position].get(item["field_id"]) if isinstance(rows, list) and 0 <= position < len(rows) and isinstance(rows[position], dict) else None
                c.execute("""INSERT INTO field_candidates(task_id,field_id,field_label,normalized_value,confidence,form_code,proposal_json,final_value_json,actual_value_json,decision,report_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id,field_id,report_id) DO UPDATE SET field_label=excluded.field_label,normalized_value=excluded.normalized_value,form_code=excluded.form_code,proposal_json=excluded.proposal_json,final_value_json=excluded.final_value_json,actual_value_json=excluded.actual_value_json,decision=excluded.decision""",
                    (task_id, item["field_id"], item.get("field_label") or item["field_id"], canonical_json(item["final_value"]), item.get("confidence"), item["form_code"], canonical_json(item), canonical_json(item["final_value"]), canonical_json(value), "unverified" if mismatches else "verified", item.get("report_id") or ""))
        if mismatches:
            self.update(task_id, "api_failed", "verifying", write_status="accepted", verify_status="failed")
            raise AdapterError("write_not_persisted", "回读不一致字段: " + ", ".join(mismatches))
        self.repo.save_event("case.update.verified", {"batch_id": batch, "field_ids": list(changes)}, task_id)
        self.update(task_id, "verifying", "verifying", write_status="verified", verify_status="verified", imported_field_count=self.verified_field_count(task_id))
        return list(changes)

    def recheck(self, task_id, *, finish=True):
        task = self.task(task_id)
        lock = _CASE_WRITE_LOCKS[hash((task.get("disease_id"), task["case_id"] or task_id)) % len(_CASE_WRITE_LOCKS)]
        with lock:
            return self._recheck_batches(task_id, finish=finish)

    def _recheck_batches(self, task_id, *, finish=True):
        task = self.task(task_id)
        project = self.business.match_disease(task["disease_dir"])
        if not project or not task.get("case_id"):
            raise AdapterError("patient_lookup_ambiguous", "病例尚未匹配")
        with self.repo.connection() as c:
            snapshot = c.execute("SELECT payload_json FROM schema_snapshot_reads WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
            batches = c.execute("SELECT * FROM write_batches WHERE task_id=? AND status NOT IN ('verified','superseded') ORDER BY id", (task_id,)).fetchall()
        if not snapshot or not batches:
            raise AdapterError("write_state_uncertain", "没有需要重新核验的写入批次")
        catalog = field_index(json.loads(snapshot[0]))
        actual = self.business.current_case(task["case_id"], project, strict=True)
        for batch in batches:
            expected = json.loads(batch["payload_json"])
            items = json.loads(batch["candidates_json"])
            positions = json.loads(batch["occurrences_json"])
            mismatches = []
            if items:
                mismatches = [item["field_id"] for item in items if not self.candidate_persisted(catalog, item, actual, positions)]
            else:
                # Older batches have no candidate manifest. Preserve their
                # whole-payload check, allowing later append-only rows.
                for key, value in expected.items():
                    got = actual["values"].get(key)
                    if key in catalog:
                        equal = same_value(catalog[key], value, got)
                    else:
                        equal = isinstance(got, list) and len(got) >= len(value)
                        if equal:
                            equal = all(isinstance(got[i], dict) and all(same_value(catalog[k], v, got[i].get(k)) if k in catalog else v == got[i].get(k) for k, v in row.items()) for i, row in enumerate(value))
                    if not equal:
                        mismatches.append(key)
            if batch["case_status_before"] is not None and str(actual.get("case_status")) != batch["case_status_before"]:
                mismatches.append("case_status")
            if mismatches and items and "case_status" not in mismatches:
                # A later, explicitly saved correction may replace this
                # failed batch. Supersede only if every affected candidate is
                # now independently verified, rather than clearing all pending
                # batches after the first successful retry.
                approved = []
                with self.repo.connection() as c:
                    for item in items:
                        row = c.execute("SELECT proposal_json,final_value_json FROM field_candidates WHERE task_id=? AND field_id=? AND report_id=? AND decision='verified'", (task_id, *candidate_key(item))).fetchone()
                        if not row or row["final_value_json"] is None:
                            break
                        approved.append({**json.loads(row["proposal_json"]), "final_value": json.loads(row["final_value_json"])})
                latest_positions = self.current_occurrences(task_id, allow_unverified=True)
                if len(approved) == len(items) and all(self.candidate_persisted(catalog, item, actual, latest_positions) for item in approved):
                    with self.repo.connection() as c:
                        c.execute("UPDATE write_batches SET status='superseded',updated_at=? WHERE id=?", (now(), batch["id"]))
                    continue
            if mismatches:
                raise AdapterError("write_not_persisted", "回读仍不一致: " + ", ".join(mismatches))
            with self.repo.connection() as c:
                c.execute("UPDATE write_batches SET status='verified',actual_json=?,updated_at=? WHERE id=?", (canonical_json(actual), now(), batch["id"]))
            self.mark_candidates_verified(task_id, catalog, items, actual, positions)
        self.update(task_id, "verifying", "verifying", write_status="verified", verify_status="verified", imported_field_count=self.verified_field_count(task_id))
        self.repo.save_event("case.update.rechecked", {"batch_ids": [x["id"] for x in batches]}, task_id)
        if finish:
            with self.repo.connection() as c:
                remaining = c.execute("SELECT count(*) FROM field_candidates WHERE task_id=? AND decision='validated'", (task_id,)).fetchone()[0]
            if remaining:
                self.update(task_id, "needs_review", "needs_review", write_status="partial", verify_status="partial", error_code="write_incomplete", error_message="已核验已提交批次，仍有字段尚未写入，请重试写入")
            else:
                self.finish(task_id, True)

    def retry_ocr(self, task_id, task):
        pages = []
        self.stage(task_id, "ocr_running", ai_status="queued")
        with self.render_task(task) as rendered:
            for path, page in rendered:
                try:
                    result = OCRAdapter(self.s).extract(path)
                    pages.append({"page": page, "text": result["text"], "provider": result.get("model"), "details": result.get("pages", []), "structured": result.get("structured", {})})
                    if (result.get("structured") or {}).get("quality", {}).get("status") == "uncertain":
                        self.issue(task_id, "ocr_table_alignment_uncertain", {"page": page, "quality": result["structured"].get("quality"), "write_blocked": True, "message": "OCR 表格行列结构待复核"})
                except AdapterError as exc:
                    self.issue(task_id, exc.code, {"page": page, "message": str(exc)}, severity="error")
        text = "\n".join(page["text"] for page in pages)
        with self.repo.connection() as c:
            c.execute("INSERT INTO ocr_results(task_id,model,text,pages_json,structured_json,input_fingerprint,ocr_version,quality_status,created_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET model=excluded.model,text=excluded.text,pages_json=excluded.pages_json,structured_json=excluded.structured_json,input_fingerprint=excluded.input_fingerprint,ocr_version=ocr_results.ocr_version+1,created_at=excluded.created_at", (task_id, "configured-ocr", text, canonical_json(pages), canonical_json({str(p["page"]): p.get("structured", {}) for p in pages}), digest(pages), 1, "unreviewed", now()))
        for page in pages:
            self.repo.save_ocr_version(task_id, page["page"], page.get("structured", {}), provider=page.get("provider"), model=page.get("provider"), input_fingerprint=digest({"page": page["page"], "text": page.get("text", "")}))
        if not text.strip():
            raise AdapterError("ocr_empty", "OCR 未获得有效文本")
        self.update(task_id, "needs_review", "ocr_completed", error_code=None, error_message=None, ai_status="queued")
        self.repo.save_event("ocr.retry.completed", {"page_count": len(pages)}, task_id)

    def retry_ocr_layout(self, task_id, task, page_number: int, region: dict | None = None):
        """Retry one known table-layout problem and preserve both versions."""
        from .ai import LLMClient, LLMError
        client = LLMClient(self.s)
        with self.render_task(task) as rendered:
            target = next(((path, page) for path, page in rendered if page == page_number), None)
        if not target:
            raise AdapterError("page_not_found", "指定图片页不存在")
        path, page = target
        try:
            result = client.complete_json(system="仅重识别给定表格局部，保留表头和行列关系，不补造不可读字符。返回 text 和 structured。", user={"page": page, "region": region or {}, "retry": "ocr_layout_retry"}, phase="ocr_layout_retry", image_path=path)
        except LLMError as exc:
            raise AdapterError(exc.code, str(exc)) from exc
        payload = {"page": page, "text": result.get("text", ""), "structured": result.get("structured", {}), "region": region or {}, "model": self.s.llm_model}
        self.repo.save_ocr_version(task_id, page, payload, provider=self.s.ocr_provider, model=self.s.llm_model, input_fingerprint=digest({"path": str(path), "region": region or {}}), quality_status="layout_retry")
        self.repo.save_event("ocr.layout_retry.completed", {"page": page, "region": region or {}, "run": client.last_request}, task_id)
        return payload

    def retry_write(self, task_id, task):
        if not task.get("case_id"):
            raise AdapterError("patient_lookup_ambiguous", "病例尚未匹配，无法直接重试写入；请先重试匹配")
        project = self.business.match_disease(task["disease_dir"])
        if not project or not project.get("code"):
            raise AdapterError("patient_lookup_ambiguous", "专病库未精确匹配")
        with self.repo.connection() as c:
            snapshot_row = c.execute("SELECT payload_json FROM schema_snapshot_reads WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
            # An explicit retry must revalidate skipped candidates too. A
            # prior attempt may have skipped a whole repeat-group batch even
            # though some sibling values are independently writable.
            rows = c.execute("SELECT proposal_json,final_value_json FROM field_candidates WHERE task_id=? AND decision IN ('validated','verified','unverified','skipped') AND final_value_json IS NOT NULL", (task_id,)).fetchall()
        if not snapshot_row or not rows:
            raise AdapterError("mapping_ambiguous", "没有可写入的已匹配字段，请先重试匹配")
        snapshot = json.loads(snapshot_row["payload_json"])
        final = []
        for row in rows:
            proposal = json.loads(row["proposal_json"] or "{}")
            if not proposal.get("field_id"):
                continue
            proposal["final_value"] = json.loads(row["final_value_json"])
            final.append(proposal)
        if not final:
            raise AdapterError("mapping_ambiguous", "没有可写入的已匹配字段，请先重试匹配")
        with self.repo.connection() as c:
            pending = c.execute("SELECT count(*) FROM write_batches WHERE task_id=? AND status NOT IN ('verified','superseded')", (task_id,)).fetchone()[0]
        if pending:
            try:
                self.recheck(task_id, finish=False)
            except AdapterError as exc:
                if exc.code != "write_not_persisted":
                    raise
        current = self.business.current_case(str(task["case_id"]), project, strict=True)
        self.stage(task_id, "validating", ai_status="completed")
        # Reuse known occurrence positions for an explicit write retry so a
        # partially persisted repeat group is updated in place, not appended.
        changes = self.save_verified(task_id, project, snapshot, current, final, operator="retry")
        self.finish(task_id, bool(changes) or bool(self.verified_field_count(task_id)))

    def run(self, task_id, mode="full"):
        task = self.task(task_id)
        try:
            analyze_only = getattr(self.s, "execution_mode", "write") == "analyze"
            if mode == "write" and analyze_only:
                raise AdapterError("analyze_mode_write_blocked", "analyze 模式禁止重试病例写入")
            # Mode-specific retries do not need to mutate or snapshot the
            # repository. Keeping this fast path also makes the safety guard
            # effective when a caller supplies a lightweight test repository.
            if mode == "ocr":
                self.retry_ocr(task_id, task)
                return
            if mode == "write":
                self.retry_write(task_id, task)
                return
            # Freeze the policy once per task. Later config edits cannot alter
            # an analysis or its eventual write authorization.
            from .ai import LLM_POLICY_VERSION, STAGE_PROFILES, stage_profile
            policy_snapshot = {
                "pipeline_version": "record-import-v1",
                "execution_mode": "analyze" if analyze_only else "write",
                "llm_policy_version": getattr(self.s, "llm_policy_version", LLM_POLICY_VERSION),
                "llm_unknown_phase_thinking": False,
                "llm_stage_profiles": {phase: stage_profile(phase, (getattr(self.s, "llm_stage_profiles", None) or {}).get(phase)) for phase in STAGE_PROFILES},
            }
            with self.repo.connection() as c:
                c.execute("UPDATE tasks SET policy_snapshot_json=?,processing_mode=? WHERE id=?", (canonical_json(policy_snapshot), "analyze" if analyze_only else "write", task_id))
            self.current_occurrences(task_id)
            if mode not in {"full", "matching"}:
                raise AdapterError("retry_mode_invalid", "未知重试方式")
            self.stage(task_id, "matching")
            project = self.business.match_disease(task["disease_dir"])
            if not project or not project.get("code"):
                raise AdapterError("patient_lookup_ambiguous", "专病库未精确匹配")
            patient = None if analyze_only else self.business.patient(str(project["code"]), task["patient_no"], project)
            if patient is None and not analyze_only:
                patient = self.business.create_patient(task["patient_no"], project)
                self.repo.save_event("case.created", {"case_id": patient.get("id") or patient.get("case_id")}, task_id)
            case_id = f"analysis:{task_id}" if analyze_only else patient.get("case_id") or patient.get("id")
            if not case_id:
                raise AdapterError("patient_lookup_ambiguous", "病例未返回 ID")
            if analyze_only:
                current = {"case_id": str(case_id), "values": {}, "forms": [], "version": None, "case_status": "1"}
                self.repo.save_event("analysis.snapshot", {"case_present": False, "values":"empty_local_snapshot"}, task_id)
            else:
                self.update(task_id, "case_snapshot", "case_snapshot", case_id=str(case_id), patient_id=str(case_id), disease_id=str(project["code"]))
                current = self.business.current_case(str(case_id), project, strict=True)
                with self.repo.connection() as c:
                    c.execute("INSERT INTO case_snapshots(task_id,case_id,version_at_read,values_json,forms_json,read_at) VALUES(?,?,?,?,?,?) ON CONFLICT(task_id) DO NOTHING", (task_id, str(case_id), str(current.get("version") or ""), canonical_json(current.get("values", {})), canonical_json(current.get("forms", [])), now()))
                    c.execute("UPDATE tasks SET case_snapshot_at=(SELECT read_at FROM case_snapshots WHERE task_id=?) WHERE id=?", (task_id, task_id))
            self.stage(task_id, "schema_loading")
            pages, images = [], []
            if mode == "matching":
                with self.repo.connection() as c:
                    row = c.execute("SELECT text,pages_json FROM ocr_results WHERE task_id=?", (task_id,)).fetchone()
                    image_rows = c.execute("SELECT * FROM task_images WHERE task_id=? ORDER BY page", (task_id,)).fetchall()
                if not row:
                    raise AdapterError("ocr_empty", "没有可复用的 OCR 结果，请先重试 OCR")
                pages = json.loads(row["pages_json"] or "[]")
                images = [{"page": x["page"], "metadata": json.loads(x["metadata_json"]), "linked": json.loads(x["form_codes_json"])} for x in image_rows]
                ocr = {"pages": pages, "text": row["text"] or ""}
            else:
                # Upload page objects even when metadata is unusable. Linking
                # waits until matching confirms each page's owning form.
                if not analyze_only:
                    self.stage(task_id, "image_uploading", image_status="uploading")
                with self.render_task(task) as rendered:
                    for path, page in rendered:
                        with self.repo.connection() as c:
                            cached = c.execute("SELECT * FROM task_images WHERE task_id=? AND page=?", (task_id, page)).fetchone()
                        try:
                            if analyze_only:
                                metadata = {}
                            else:
                                metadata = json.loads(cached["metadata_json"]) if cached else self.business.attach_metadata(str(case_id), path, project, forms=[])
                                with self.repo.connection() as c:
                                    c.execute("INSERT INTO task_images(task_id,page,metadata_json,status) VALUES(?,?,?,'stored') ON CONFLICT(task_id,page) DO NOTHING", (task_id, page, canonical_json(metadata)))
                                images.append({"page": page, "metadata": metadata, "linked": json.loads(cached["form_codes_json"]) if cached else []})
                        except AdapterError as exc:
                            self.issue(task_id, "attachment_failed", {"page": page, "message": str(exc)}, severity="error")
                        self.stage(task_id, "ocr_running")
                        try:
                            result = OCRAdapter(self.s).extract(path)
                            pages.append({"page": page, "text": result["text"], "provider": result.get("model"), "details": result.get("pages", []), "structured": result.get("structured", {})})
                            if (result.get("structured") or {}).get("quality", {}).get("status") == "uncertain":
                                self.issue(task_id, "ocr_table_alignment_uncertain", {"page": page, "quality": result["structured"].get("quality"), "write_blocked": True, "message": "OCR 表格行列结构待复核"})
                        except AdapterError as exc:
                            self.issue(task_id, exc.code, {"page": page, "message": str(exc)}, severity="error")
                ocr = {"pages": pages, "text": "\n".join(p["text"] for p in pages)}
                with self.repo.connection() as c:
                    c.execute("INSERT INTO ocr_results(task_id,model,text,pages_json,structured_json,input_fingerprint,ocr_version,quality_status,created_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET model=excluded.model,text=excluded.text,pages_json=excluded.pages_json,structured_json=excluded.structured_json,input_fingerprint=excluded.input_fingerprint,ocr_version=ocr_results.ocr_version+1,created_at=excluded.created_at", (task_id, "configured-ocr", ocr["text"], canonical_json(pages), canonical_json({str(p["page"]): p.get("structured", {}) for p in pages}), digest(pages), 1, "unreviewed", now()))
                for page in pages:
                    self.repo.save_ocr_version(task_id, page["page"], page.get("structured", {}), provider=page.get("provider"), model=page.get("provider"), input_fingerprint=digest({"page": page["page"], "text": page.get("text", "")}))
                self.update(task_id, "ocr_running", "ocr_running", image_status="stored" if images else "failed")
            if not ocr["text"].strip():
                raise AdapterError("ocr_empty", "OCR 未获得有效文本，原图对象已保留")
            self.stage(task_id, "schema_loading")
            snapshot = self.business.crf_snapshot(project)
            self.store_snapshot(task_id, snapshot)
            # Materialize one assignment record per frozen image before field
            # extraction. A single-form CRF can be assigned deterministically.
            # Multi-form pages remain explicitly unresolved until the matching
            # stage produces evidence, so later candidates cannot invent a
            # source form.
            from .crf import normalize_fields
            form_codes = list(dict.fromkeys(field.get("form_code") for field in normalize_fields(snapshot) if field.get("form_code")))
            with self.repo.connection() as c:
                existing_pages = {row[0] for row in c.execute("SELECT page FROM page_form_assignments WHERE task_id=?", (task_id,)).fetchall()}
            for page in pages:
                if page["page"] in existing_pages:
                    continue
                assignment = {
                    "form_code": form_codes[0] if len(form_codes) == 1 else None,
                    "form_name": form_codes[0] if len(form_codes) == 1 else None,
                    "certainty": "determined" if len(form_codes) == 1 else "unresolved",
                    "evidence": {"source_page": page["page"], "source_text": (page.get("text") or "")[:500]},
                }
                if hasattr(self.repo, "save_page_assignment"):
                    self.repo.save_page_assignment(task_id, page["page"], assignment, snapshot_hash=snapshot.get("snapshot_hash"))
            client = LLMClient(self.s)
            assignments = self.match_page_forms(task_id, client, snapshot, pages)
            for evaluation in range(2):
                # Record once per matching attempt, not for each report/batch
                # or a re-evaluation caused by a changed CRF.
                started = {"matching_started_at": now()} if evaluation == 0 else {}
                self.stage(task_id, "ai_suggesting", ai_status="running", **started)
                if len(pages) == 1:
                    # A standalone image is already one complete evidence unit;
                    # report grouping adds no value and can misclassify sparse OCR.
                    groups = [{"id": "pages-1", "title": task["name"], "pages": [pages[0]["page"]], "uncertain": False}]
                else:
                    try:
                        plan = self.ai_run(task_id, client, "group_reports", 0, {"ocr": compact_ocr(ocr)})
                        groups = report_groups(plan, pages)
                    except LLMError as exc:
                        groups = [{"id": f"pages-{page['page']}", "title": f"{task['name']} · 第 {page['page']} 页（报告边界待复核）", "pages": [page["page"]], "uncertain": True} for page in pages]
                        self.repo.save_event("reports.grouping_fallback", {"reason": exc.code, "page_count": len(pages)}, task_id)
                with self.repo.connection() as c:
                    c.execute("UPDATE tasks SET report_groups_json=? WHERE id=?", (canonical_json(groups), task_id))
                self.repo.save_event("reports.grouped", {"count": len(groups), "groups": groups}, task_id)
                examinations = self.persist_examinations(task_id, groups, assignments)
                self.repo.save_event("examinations.grouped", {"count": len(examinations)}, task_id)
                final, problems = self.evaluate_reports(task_id, client, snapshot, current, pages, groups)
                latest = self.business.crf_snapshot(project)
                if (latest["snapshot_hash"], latest["version_number"], latest.get("form_id")) == (snapshot["snapshot_hash"], snapshot["version_number"], snapshot.get("form_id")):
                    break
                self.issue(task_id, "schema_changed", {"previous_hash": snapshot["snapshot_hash"], "snapshot_hash": latest["snapshot_hash"], "resolved_by_rule": evaluation == 0})
                if evaluation:
                    raise AdapterError("schema_changed", "CRF 持续变化，停止写入")
                snapshot = latest
                self.store_snapshot(task_id, snapshot)
            for problem in problems:
                self.issue(task_id, problem["code"], problem)
            self.stage(task_id, "validating", ai_status="completed")
            catalog = field_index(snapshot)
            with self.repo.connection() as c:
                c.execute("DELETE FROM field_candidates WHERE task_id=?", (task_id,))
                for item in final:
                    c.execute("INSERT INTO field_candidates(task_id,field_id,field_label,raw_value,normalized_value,confidence,source_page,source_text,form_code,proposal_json,final_value_json,decision,report_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,'validated',?) ON CONFLICT(task_id,field_id,report_id) DO UPDATE SET field_label=excluded.field_label,raw_value=excluded.raw_value,normalized_value=excluded.normalized_value,confidence=excluded.confidence,source_page=excluded.source_page,source_text=excluded.source_text,form_code=excluded.form_code,proposal_json=excluded.proposal_json,final_value_json=excluded.final_value_json,decision=excluded.decision", (task_id, item["field_id"], item["field_label"], canonical_json(item.get("raw_value")), canonical_json(item["final_value"]), item["confidence"], item.get("source_page"), item.get("source_text"), item["form_code"], canonical_json(item), canonical_json(item["final_value"]), item.get("report_id") or ""))
                    candidate_id = c.execute("SELECT id FROM field_candidates WHERE task_id=? AND field_id=? AND report_id=?", (task_id, item["field_id"], item.get("report_id") or "")).fetchone()[0]
                    c.execute("INSERT INTO candidate_evidence(candidate_id,task_id,image_id,cell_id,source_form_code,examination_id,raw_text,normalized_value_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (candidate_id, task_id, item.get("image_id"), item.get("cell_id"), item.get("source_form_code"), item.get("examination_id"), item.get("source_text"), canonical_json(item.get("final_value")), now()))
            # Only confirmed candidates justify form links; never use project code.
            linked_pages = {}
            for image in ([] if analyze_only else images):
                wanted = {x["form_code"] for x in final if image["page"] in x.get("report_pages", [x.get("source_page")])}
                forms = [{"code": code, "name": next((" / ".join(x["form_path"][:-1]) for x in catalog.values() if x["form_code"] == code), code)} for code in sorted(wanted - set(image["linked"]))]
                try:
                    self.business.link_image(str(case_id), project, image["metadata"], forms)
                    linked = sorted(wanted | set(image["linked"]))
                    linked_pages[image["page"]] = linked
                    with self.repo.connection() as c:
                        c.execute("UPDATE task_images SET form_codes_json=?,status=? WHERE task_id=? AND page=?", (canonical_json(linked), "linked" if linked else "stored", task_id, image["page"]))
                except AdapterError as exc:
                    self.issue(task_id, "attachment_failed", {"page": image["page"], "message": str(exc)})
            self.update(task_id, "validating", "validating", image_status="linked" if images and all(linked_pages.get(x["page"]) for x in images) else "pending")
            if analyze_only:
                self.repo.save_event("analysis.completed", {"candidate_count": len(final), "business_write_calls": 0}, task_id)
                self.update(task_id, "analysis_completed", "analysis_completed", write_status="not_run", verify_status="not_applicable", imported_field_count=0)
            else:
                changes = self.save_verified(task_id, project, snapshot, current, final) if final else []
                self.finish(task_id, bool(changes))
        except (AdapterError, LLMError, ValueError) as exc:
            code = getattr(exc, "code", "schema_invalid")
            self.issue(task_id, code, {"message": str(exc)}, severity="error")
            status = "ocr_failed" if code.startswith("ocr_") else "patient_unmatched" if code.startswith("patient_") else "api_failed" if code in {"api_failed", "business_api_failed", "write_not_persisted"} else "needs_review"
            self.update(task_id, status, "error", error_code=code, error_message=str(exc), ai_status="failed" if code.startswith("ai_") else self.task(task_id).get("ai_status"))

    def finish(self, task_id, wrote=False):
        task = self.task(task_id)
        with self.repo.connection() as c:
            issues = c.execute("SELECT field_id,payload_json FROM review_issues WHERE task_id=? AND status='open' ORDER BY id", (task_id,)).fetchall()
        count = len(issues)
        verified = task.get("verify_status") == "verified" or wrote
        if not wrote and not count and task.get("stage") == "validating":
            status = "scanned_no_fields"
        else:
            status = ("succeeded_with_issues" if count else "succeeded") if verified else "needs_review"
        blocked = []
        for issue in issues:
            payload = json.loads(issue["payload_json"])
            if payload.get("write_blocked"):
                message = payload["message"]
                if issue["field_id"]:
                    message = issue["field_id"] + "：" + message
                if message not in blocked:
                    blocked.append(message)
        self.update(task_id, status, status,
                    error_code="write_validation_blocked" if status == "needs_review" and blocked else None,
                    error_message="写入校验拦截：" + "；".join(blocked) if status == "needs_review" and blocked else None)
