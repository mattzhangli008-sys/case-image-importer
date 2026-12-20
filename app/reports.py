"""Report boundaries and deterministic reconciliation before any case write."""
from collections import defaultdict
import re

from .ai import LLMError, ReportPlan
from .crf import same_value, validate_value
from .write_plan import candidate_key, target_key


def numbered_field_candidates(fields, pages, *, include_single=False):
    """Diagnostic clues only. Match template labels without assuming a table layout."""
    labels = defaultdict(list)
    for field in fields.values():
        full = field["label"].strip().casefold()
        labels[full].append(field)
        short = re.sub(r"[(（][^()（）]+[)）]$", "", full).strip()
        if short and short != full:
            labels[short].append(field)

    by_group = defaultdict(dict)
    for page in pages:
        # The following line is a clue, not a verified column mapping.
        lines = page["text"].splitlines(keepends=True)
        for i in range(len(lines) - 2):
            if not lines[i].strip().isdecimal():
                continue
            matches = labels.get(lines[i+1].strip().casefold(), ())
            if len(matches) != 1:
                continue
            field = matches[0]
            parent = field.get("repeat_group")
            if not parent or field.get("unit") or field.get("has_unit") in (True, "Y"):
                continue
            raw = lines[i+2].strip()
            value, error = validate_value(field, raw)
            if error:
                continue
            code = field["field_id"]
            by_group[parent].setdefault(code, []).append(dict(
                field_id=code, form_code=field["form_code"], source_page=page["page"],
                source_text="".join(lines[i:i+3]).strip(), raw_value=raw, proposed_value=value,
                confidence=0, action="review", issue_codes=["column_uncertain"],
                numbered_clue=True, reason="编号行包含模板字段名，未确定该行的列对应关系"))
    return [row for matches in by_group.values() if include_single or len(matches) > 1
            for rows in matches.values() for row in rows]


def report_groups(plan, pages):
    groups = ReportPlan.model_validate(plan).model_dump()["reports"]
    expected = [p["page"] for p in pages]
    seen = []
    for group in groups:
        numbers = group["pages"]
        if numbers != list(range(numbers[0], numbers[-1] + 1)):
            raise LLMError("ai_grouping_invalid", "报告分组页码必须连续且按原页码递增")
        seen.extend(numbers)
        group["id"] = "pages-" + "-".join(map(str, numbers))
    if sorted(seen) != sorted(expected) or len(set(seen)) != len(seen):
        raise LLMError("ai_grouping_invalid", "报告分组必须覆盖全部 OCR 页，且每页只出现一次")
    return sorted(groups, key=lambda g: g["pages"][0])


def reconcile_candidates(fields, items):
    """Resolve conflicts within the configured instance and explicit dependencies."""
    from .decisions import hold
    by_field = defaultdict(list)
    for item in items:
        by_field[item["field_id"]].append(item)

    slots = defaultdict(list)
    for item in items:
        if not item.get("numbered_clue"):
            slots[candidate_key(item)].append(item)
        item["sources"] = [{k: item.get(k) for k in
                            ("source_report", "source_page", "source_text", "confidence", "layout", "source_kind")}]

    def scope(item):
        field = fields.get(item["field_id"], {})
        group = field.get("policy", {}).get("conflict_group") or item["field_id"]
        return field.get("repeat_group"), target_key(item), group

    conflicts = {}
    for (code, _, ref), suggestions in slots.items():
        field = fields.get(code)
        if not field:
            continue
        if any("multiple_objects" in x["reasons"] for x in suggestions):
            conflicts[scope(suggestions[0])] = "multiple_objects"
        elif len(suggestions) > 1 and (ref or len({x["source_report"] for x in suggestions}) > 1):
            values = [validate_value(field, x.get("final_value", x.get("proposed_value"))) for x in suggestions]
            if any(err or not same_value(field, values[0][0], v) for v, err in values):
                conflicts[scope(suggestions[0])] = "cross_report_conflict"
    for item in items:
        if item["disposition"] != "adjudicated" and scope(item) in conflicts:
            hold(item, conflicts[scope(item)])

    # A held prerequisite must not be silently replaced by an old case value.
    changed = True
    while changed:
        changed = False
        eligible = defaultdict(set)
        for item in items:
            if item["disposition"] in {"auto", "consistent"}:
                eligible[item.get("repeat_group"), target_key(item)].add(item["field_id"])
        for item in items:
            if item["disposition"] != "auto":
                continue
            field = fields[item["field_id"]]
            if item.get("mapped_by") == "source_row":
                present = eligible[field["repeat_group"], target_key(item)]
                required = item.get("required_cells", [])
                if not present.issuperset(required):
                    hold(item, "required_field_missing")
                    changed = True
            if item.get("row_anchor") and item["row_anchor"] not in eligible[field["repeat_group"], target_key(item)]:
                hold(item, "missing_identity")
                changed = True
            if field.get("match") == "explicit":
                present = eligible[field["repeat_group"], target_key(item)]
                required = field["key_fields"] + ([field["parent_link"]] if field.get("parent_link") else [])
                if not item.get("occurrence_id") or not present.issuperset(required):
                    hold(item, "missing_identity")
                    changed = True
                elif not present.intersection(field["fact_fields"]):
                    hold(item, "missing_fact")
                    changed = True
            dependencies = field.get("depend_on") or []
            if isinstance(dependencies, dict):
                dependencies = [dependencies]
            for dep in dependencies:
                if not isinstance(dep, dict):
                    continue
                if any(x["disposition"] in {"reject", "review"} and
                       (not x.get("repeat_group") or target_key(x) == target_key(item))
                       for x in by_field.get(dep.get("field_code"), [])):
                    hold(item, "field_dependency_invalid")
                    changed = True
                    break

    unique = {}
    for item in items:
        if item["disposition"] != "auto":
            continue
        key = candidate_key(item)
        if key in unique:
            prior = unique[key]
            prior["sources"].extend(x for x in item["sources"] if x not in prior["sources"])
            prior["report_pages"] = sorted(set(prior["report_pages"] + item["report_pages"]))
            item["disposition"] = "duplicate"
        else:
            unique[key] = item


def reconcile_reports(fields, results):
    """Compatibility entry point for callers supplying separately accepted candidates."""
    from .decisions import outcomes
    items = []
    for group, proposal, accepted in results:
        for raw in proposal["candidates"]:
            code = raw["field_id"]
            chosen = next((x for x in accepted if x["field_id"] == code and x.get("occurrence_id") == raw.get("occurrence_id") and
                           x.get("proposed_value") == raw.get("proposed_value")), None)
            parent = fields.get(code, {}).get("repeat_group")
            items.append({**raw, **(chosen or {}), "source_report": group["id"],
                          "report_id": group["id"] if parent else "", "report_pages": group["pages"],
                          "disposition": "auto" if chosen else "excluded", "reasons": []})
    reconcile_candidates(fields, items)
    return outcomes(items)
