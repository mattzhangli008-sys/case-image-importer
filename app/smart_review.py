"""Bounded second pass over specific template fields and their original OCR spans."""
from collections import defaultdict
from copy import deepcopy
import re
import time

from .ai import LLMError, suggestion_system_prompt
from .crf import canonical_json, plain_value, same_value, validate_value
from .decisions import issue_applies, locate_evidence
from .reports import reconcile_candidates
from .row_mapping import assess_report, page_boxes
from .token_budget import estimate_text_tokens
from .write_plan import target_key

CONFLICTS = {"cross_report_conflict", "value_conflict", "model_disagreement"}
OBJECTS = {"multiple_objects", "missing_identity", "missing_fact"}
UNCERTAIN = {"semantic_uncertain", "low_confidence", "mapping_ambiguous", "enum_unmapped",
             "field_uncertain", "ocr_uncertain", "evidence_uncertain", "field_dependency_invalid",
             "semantic_mismatch", "column_uncertain", "report_group_ambiguous"}
MAX_FIELDS = 12
MAX_INPUT = 8192


def label_hits(fields, pages):
    """Exact, nonempty key/value lines. An empty template cell alone is never a trigger."""
    labels = defaultdict(set)
    for fid, field in fields.items():
        if field.get("projection_only"):
            continue
        for label in [field["label"], *field.get("policy", {}).get("concept", [])]:
            key = label.strip().casefold()
            if len(key) >= 2:
                labels[key].add(fid)
    hits = defaultdict(list)
    for page, text in pages.items():
        for line in text.splitlines():
            match = re.fullmatch(r"\s*([^:：\t]{2,100}?)\s*[:：\t]\s*(\S.{0,300})", line)
            if not match:
                continue
            ids = labels.get(match[1].strip().casefold(), ())
            for fid in sorted(ids):
                hits[fid].append((page, line.strip(), match[2].strip(), len(ids)))
    return hits


def triggers(items, fields, hits, settings, current):
    values = {(x["field_id"], target_key(x)): plain_value(x["final_value"]) for x in items
              if x["disposition"] in {"auto", "consistent"}}
    reasons = defaultdict(set)
    by_field = defaultdict(list)
    holds = set()
    for item in items:
        fid = item["field_id"]
        if fid not in fields:
            continue
        by_field[fid].append(item)
        if item.get("numbered_clue"):
            reasons[fid].add("column_uncertain")
            continue
        if item.get("outside_catalog") or item.get("mapped_by") == "source_row":
            # Source rows have their own per-occurrence requests below.
            continue
        codes = set(item["reasons"])
        deps = fields[fid].get("depend_on") or []
        for dep in ([deps] if isinstance(deps, dict) else deps):
            if not isinstance(dep, dict) or dep.get("field_code") not in fields or "value" not in dep:
                continue
            parent = dep["field_code"]
            key = target_key(item) if fields[parent].get("repeat_group") else ("", "")
            expected = dep["value"] if isinstance(dep["value"], list) else [dep["value"]]
            actual = values.get((parent, key), plain_value(current.get("values", {}).get(parent)))
            if actual is not None and str(actual) not in {str(x) for x in expected}:
                codes.add("field_dependency_invalid")
                holds.add((fid, item["source_report"], item.get("occurrence_id") or "", "field_dependency_invalid"))
        if codes & CONFLICTS:
            if settings.llm_review_conflicts:
                reasons[fid].update(codes & CONFLICTS)
        elif codes & OBJECTS:
            if settings.llm_review_objects:
                reasons[fid].update(codes & OBJECTS)
        elif codes & UNCERTAIN:
            reasons[fid].update(codes & UNCERTAIN)
    for fid, rows in hits.items():
        if not by_field[fid]:
            if settings.llm_review_coverage:
                reasons[fid].add("coverage_gap")
        elif len(rows) > len(by_field[fid]) and settings.llm_review_objects:
            reasons[fid].add("multiple_objects")
            for item in by_field[fid]:
                if item.get("mapped_by") == "source_row":
                    continue
                if not fields[fid].get("repeat_group") or sum(
                        page in item["report_pages"] for page, *_ in rows) > sum(
                        x["source_report"] == item["source_report"] for x in by_field[fid]):
                    holds.add((fid, item["source_report"], item.get("occurrence_id") or "", "multiple_objects"))
    return reasons, by_field, holds


def request_for(ids, reasons, by_field, hits, catalog, pages, groups, snapshot, current):
    spans = defaultdict(list)
    def include(page, quote):
        text = pages.get(page, "")
        actual = locate_evidence(text, (quote or "").strip())
        if actual:
            for match in re.finditer(re.escape(actual), text):
                spans[page].append((max(0, match.start() - 160), match.end() + 160))

    for fid in ids:
        for item in by_field[fid]:
            include(item["source_page"], item.get("source_text"))
        for page, line, *_ in hits.get(fid, []):
            include(page, line)
    excerpts = []
    for page, intervals in sorted(spans.items()):
        merged = []
        for start, end in sorted(intervals):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(end, merged[-1][1])
            else:
                merged.append([start, end])
        excerpts.extend({"page": page, "text": pages[page][a:b]} for a, b in merged)
    return {
        "ocr": {"pages": excerpts},
        "reports": [{**g, "pages": [p for p in g["pages"] if p in spans]}
                    for g in groups if any(p in spans for p in g["pages"])],
        "schema": {k: snapshot[k] for k in ("snapshot_hash", "version_number")},
        "fields": {fid: catalog[fid] for fid in ids},
        "current_values": {fid: current["values"][fid] for fid in ids if fid in current.get("values", {})},
        "review_reasons": {fid: sorted(reasons[fid]) for fid in ids},
    }


def direct_match(field, row, hit):
    """Only a unique literal label/value pair may fill a previously missing scalar."""
    page, line, raw, count = hit
    if (count != 1 or row["source_page"] != page or row["source_text"].strip() != line
            or field.get("repeat_group") or field.get("projection_only")
            or field.get("policy") or field.get("depend_on") or field.get("unit")
            or not re.fullmatch(re.escape(field["label"].strip()) + r"\s*[:：\t]\s*.+", line, re.I)):
        return False
    value, error = validate_value(field, raw)
    return not error and same_value(field, value, row["proposed_value"])


def apply_answers(ids, answers, reasons, by_field, hits, fields, proposals, groups, threshold):
    """Retain every conflict. An independent match can only clear isolated low confidence."""
    owners = {page: g for g in groups for page in g["pages"]}
    changes = {}
    for fid in ids:
        field = fields[fid]
        originals = by_field[fid]
        choices = [[x for x in answer["candidates"] if x["field_id"] == fid] for answer in answers]
        changes[fid] = "pending"
        for item in originals:
            for raw in proposals[item["source_report"]]["candidates"]:
                if raw["field_id"] == fid and raw["source_page"] == item["source_page"]:
                    raw["smart_review"] = {"reasons": sorted(reasons[fid]), "rounds": [
                        [r for r in batch if r["source_page"] == item["source_page"]] for batch in choices]}
        if any(len(rows) != 1 or any(issue_applies(n, fid, "") for n in answer.get("issues", []))
               for rows, answer in zip(choices, answers)):
            continue
        rows = [batch[0] for batch in choices]
        row = min(rows, key=lambda r: r["confidence"])
        group = owners[row["source_page"]]
        if any(
                r["source_page"] != row["source_page"] or r["source_text"] != row["source_text"]
                or r.get("occurrence_id") or r.get("issue_codes") or r.get("action") != "fill"
                or r.get("form_code") not in (None, field["form_code"])
                or r["confidence"] < threshold or validate_value(field, r["proposed_value"])[1]
                or not same_value(field, row["proposed_value"], r["proposed_value"]) for r in rows):
            continue
        target = proposals[group["id"]]["candidates"]
        if (not originals and len(hits[fid]) == 1 and direct_match(field, row, hits[fid][0])
                and not any(x["field_id"] == fid for p in proposals.values() for x in p["candidates"])):
            target.append({**row, "form_code": field["form_code"], "smart_review": {"reasons": ["coverage_gap"]}})
            changes[fid] = "recovered"
        elif (len(originals) == 1 and reasons[fid] == {"low_confidence"}
              and originals[0]["reasons"] == ["low_confidence"] and not field.get("repeat_group")
              and not originals[0].get("mapped_by") and originals[0]["source_page"] == row["source_page"]
              and originals[0]["source_text"] == row["source_text"]
              and (not hits.get(fid) or len(hits[fid]) == 1 and direct_match(field, row, hits[fid][0]))
              and same_value(field, originals[0]["proposed_value"], row["proposed_value"])):
            for raw in target:
                if (raw["field_id"] == fid and raw.get("smart_review") and not raw.get("outside_catalog")
                        and raw.get("source_text") == row["source_text"]):
                    raw["smart_review"]["initial_confidence"] = raw["confidence"]
                    raw["confidence"] = row["confidence"]
                    changes[fid] = "confirmed"
    return changes


def apply_row_answers(ids, answers, reasons, key, fields, proposals, groups, pages, current, positions, threshold, boxes):
    """Only replace a held cell after re-binding the response to the same row."""
    rid, page, ref = key
    group = next(g for g in groups if g["id"] == rid)
    proposal = proposals[rid]
    changes = dict.fromkeys(ids, "pending")
    if not answers:
        return changes
    for fid in ids:
        if any(issue_applies(note, fid, ref) for a in answers for note in a.get("issues", [])):
            continue
        choices = [[x for x in a["candidates"] if x["field_id"] == fid] for a in answers]
        if any(len(rows) != 1 for rows in choices):
            continue
        rows = [batch[0] for batch in choices]
        row = min(rows, key=lambda x: x["confidence"])
        field = fields[fid]
        if any(r["source_page"] != page or r["source_text"] != row["source_text"]
               or r.get("action") != "fill" or r.get("issue_codes") or r.get("occurrence_id")
               or r.get("form_code") not in (None, field["form_code"])
               or r["confidence"] < threshold or validate_value(field, r["proposed_value"])[1]
               or not same_value(field, row["proposed_value"], r["proposed_value"])
               or r.get("raw_value") != row.get("raw_value") for r in rows):
            continue
        before = assess_report(fields, current, proposal, threshold, pages, group, positions, boxes)
        reconcile_candidates(fields, before)
        indices = [i for i, x in enumerate(before) if x["field_id"] == fid and x["occurrence_id"] == ref]
        if len(indices) > 1 or reasons[fid] - {"coverage_gap", "low_confidence", "column_uncertain",
                                               "semantic_uncertain", "report_group_ambiguous"}:
            continue
        trial = deepcopy(proposal)
        target = trial["candidates"]
        index = indices[0] if indices else len(target)
        evidence = {"reasons": sorted(reasons[fid]), "rounds": choices}
        candidate = {**row, "form_code": field["form_code"], "smart_review": evidence}
        if indices:
            if (before[index]["disposition"] != "review"
                    or set(target[index].get("issue_codes", [])) - {"column_uncertain"}):
                continue
            evidence["initial"] = target[index]
            target[index] = candidate
        else:
            target.append(candidate)
        checked = assess_report(fields, current, trial, threshold, pages, group, positions, boxes)
        reconcile_candidates(fields, checked)
        new = checked[index]
        if (new["occurrence_id"] == ref and new.get("cell_verified") and new["disposition"] == "auto"
                and not any(x["disposition"] == "auto" and y["disposition"] in {"reject", "review"}
                            for x, y in zip(before, checked))):
            proposal["candidates"] = target
            changes[fid] = "corrected" if indices else "recovered"
    return changes


def review(pipeline, task, client, snapshot, fields, catalog, current, pages, groups, proposals, problems, uncertain_routes=()):
    settings = client.s
    text = {p["page"]: p["text"] for p in pages}
    positions = pipeline.current_occurrences(task)
    boxes = page_boxes(pages)
    items = []
    for group in groups:
        items.extend(assess_report(fields, current, deepcopy(proposals[group["id"]]),
                                   settings.confidence_threshold, text, group, positions, boxes))
    reconcile_candidates(fields, items)
    hits = label_hits(fields, text)
    reasons, by_field, holds = triggers(items, fields, hits, settings, current)
    if settings.llm_review_coverage:
        # With an empty extraction or ambiguous route, recall literal labels
        # in prose as review-only clues. Never infer values from empty cells.
        for group in groups:
            rid = group["id"]
            found = proposals[rid]["candidates"]
            if found and rid not in uncertain_routes:
                continue
            for fid, field in fields.items():
                label = field["label"].strip()
                if len(label) < 2 or field.get("projection_only") or hits.get(fid) or by_field.get(fid):
                    continue
                for page in group["pages"]:
                    if label in text[page]:
                        hits[fid].append((page, label, "", 0))
                        reasons[fid].add("route_uncertain" if found else "coverage_gap")
            if not found and not any(page in group["pages"] for rows in hits.values() for page, *_ in rows):
                problems.append({"code": "smart_review_pending", "report": group, "status": "no_field_clue",
                                 "message": "未提取到候选，原文中未定位到模板字段，请核对报告与模板是否匹配"})
    # A second labelled value can expose an object the first pass missed.
    # Keep that hold even if the review is unavailable or inconclusive.
    for fid, report, occurrence, code in sorted(holds):
        for raw in proposals[report]["candidates"]:
            if raw["field_id"] == fid and (raw.get("occurrence_id") or "") == occurrence:
                if code not in raw.setdefault("issue_codes", []):
                    raw["issue_codes"].append(code)
    row_requests = defaultdict(lambda: defaultdict(set))
    for item in items:
        if item.get("mapped_by") != "source_row":
            continue
        key = (item["source_report"], item["source_page"], item["occurrence_id"])
        codes = set(item["reasons"])
        if codes & UNCERTAIN or (codes & OBJECTS and settings.llm_review_objects) or (
                codes & CONFLICTS and settings.llm_review_conflicts):
            row_requests[key][item["field_id"]].update(codes)
        if settings.llm_review_coverage:
            for fid in item.get("missing_columns", []):
                row_requests[key][fid].add("coverage_gap")
    if not reasons and not row_requests:
        return

    limit = min(MAX_INPUT, pipeline._input_budget(client))
    def priority(fid):
        codes = reasons[fid]
        if codes in ({"coverage_gap"}, {"low_confidence"}) and not fields[fid].get("repeat_group"):
            return 0, fid
        return (1 if codes & CONFLICTS else 2 if codes & OBJECTS else 3, fid)

    def run(ids, key=None):
        issues = reasons if key is None else row_requests[key]
        if key is None:
            inputs = request_for(ids, reasons, by_field, hits, catalog, text, groups, snapshot, current)
        else:
            rid, page, ref = key
            example = next(x for x in items if x["occurrence_id"] == ref and x["source_report"] == rid)
            layout = example["layout"]
            inputs = request_for(ids, issues, defaultdict(list), {}, catalog, text, groups, snapshot, current)
            inputs["target_row"] = {"page": page, "start": layout["start"], "end": layout["end"],
                                    "text": text[page][layout["start"]:layout["end"]]}
            inputs["reports"] = [{**g, "pages": [page]} for g in groups if g["id"] == rid]
            intervals = [(layout["header_start"], layout["header_end"]),
                         (max(0, layout["start"] - 160), layout["end"] + 160)]
            inputs["ocr"]["pages"] = [{"page": page, "start": a, "text": text[page][a:b]}
                                      for a, b in intervals]
        size = estimate_text_tokens(suggestion_system_prompt("dispute", inputs)) + estimate_text_tokens(canonical_json(inputs))
        if len(ids) > 1 and size > limit:
            mid = len(ids) // 2
            run(ids[:mid], key)
            run(ids[mid:], key)
            return
        event = {"reasons": inputs["review_reasons"], "input_estimate": size, "effort": settings.llm_review_effort}
        answers = []
        status = "completed"
        started = time.monotonic()
        if size > limit:
            status = "context_limit"
        elif not inputs["ocr"]["pages"]:
            status = "no_evidence"
        else:
            for number in range(1, settings.llm_dispute_rounds + 1):
                if client.review_remaining < 1:
                    status = "budget_exhausted"
                    break
                pipeline.stage(task, "dispute_review", ai_status="running")
                before = time.monotonic()
                try:
                    answer = pipeline.ai_run(task, client, "dispute", number, inputs)
                except LLMError as exc:
                    status = exc.code
                    break
                finally:
                    client.review_remaining = max(0, client.review_remaining - (time.monotonic() - before))
                if not client.review_remaining:
                    status = "budget_exhausted"
                    break
                invalid = {candidate["field_id"] for candidate in answer["candidates"]
                           if candidate["field_id"] not in ids or not any(
                               p["page"] == candidate["source_page"]
                               and locate_evidence(p["text"], (candidate.get("source_text") or "").strip())
                               for p in inputs["ocr"]["pages"])}
                if invalid:
                    valid = [x for x in answer["candidates"] if x["field_id"] not in invalid]
                    if not valid:
                        status = "invalid_evidence"
                        break
                    answer = {**answer, "candidates": valid}
                answers.append(answer)
        changes = {fid: "pending" for fid in ids}
        if status == "completed" and key is not None:
            changes = apply_row_answers(ids, answers, issues, key, fields, proposals, groups, text,
                                        current, positions, settings.confidence_threshold, boxes)
        elif status == "completed":
            changes = apply_answers(ids, answers, reasons, by_field, hits, fields, proposals, groups,
                                    settings.confidence_threshold)
        pending = [fid for fid in ids if changes[fid] == "pending"]
        if pending:
            labels = {"budget_exhausted": "复核预算用尽", "invalid_evidence": "复核证据不符",
                      "context_limit": "证据超过上下文上限", "no_evidence": "缺少可定位原文",
                      "completed": "需确认取值或归属", "ai_request_timeout": "复核超时"}
            problems.append({"code": "smart_review_pending", "field_ids": pending,
                             "pages": sorted({p["page"] for p in inputs["ocr"]["pages"]}),
                             "occurrence_id": key[2] if key else "",
                             "status": status, "message": "疑点仍需人工核对（" + labels.get(status, "复核失败") + "） " +
                             "、".join(fields[fid]["label"] for fid in pending)})
        pipeline.repo.save_event("smart_review.result", {**event, "status": status, "changes": changes,
                                 "elapsed_ms": round((time.monotonic() - started) * 1000),
                                 "remaining_sec": round(client.review_remaining, 2)}, task)

    for key, requested in row_requests.items():
        ordered = sorted(requested)
        for start in range(0, len(ordered), MAX_FIELDS):
            run(ordered[start:start + MAX_FIELDS], key)

    # Do not include unrelated pages in the same request just to fill a batch.
    batches = defaultdict(list)
    for fid in sorted(reasons, key=priority):
        source = {x["source_page"] for x in by_field[fid]} | {x[0] for x in hits.get(fid, [])}
        batches[(priority(fid)[0] == 0, tuple(sorted(source)))].append(fid)
    for ordered in batches.values():
        for start in range(0, len(ordered), MAX_FIELDS):
            run(ordered[start:start + MAX_FIELDS])
