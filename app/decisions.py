"""Conservative decision policy shared by automated and manual entry."""
from __future__ import annotations

from collections import Counter
from .crf import field_index, validate_value, same_value, canonical_json, is_null_value


def evidence_key(candidate):
    return (candidate.get("source_page"), candidate.get("source_text"), canonical_json(candidate.get("proposed_value")))


def disputed_codes(snapshot: dict, current: dict, proposal: dict, threshold: float) -> list[str]:
    fields = field_index(snapshot)
    codes = list(proposal.get("issues", []))
    forms = {x.get("form_code") for x in proposal.get("candidates", [])}
    evidence = Counter(evidence_key(x) for x in proposal.get("candidates", []))
    if any(x > 1 for x in evidence.values()):
        codes.append("mapping_ambiguous")
    if len(forms) > 1 or not proposal.get("primary_form_code"):
        codes.append("mapping_ambiguous")
    for item in proposal.get("candidates", []):
        field = fields.get(item["field_id"])
        old = current.get("values", {}).get(item["field_id"])
        if not field or field.get("form_code") != item["form_code"]:
            codes.append("mapping_ambiguous")
        if field and old not in (None, "", [], {}) and not same_value(field, item["proposed_value"], old) and not field.get("repeat_group"):
            codes.append("value_conflict")
        if item.get("confidence", 0) < threshold:
            codes.append("evidence_uncertain")
        if item.get("action") == "review":
            codes.append("semantic_uncertain")
        codes.extend(item.get("issue_codes", []))
    return list(dict.fromkeys(codes))


MESSAGES = {
    "mapping_ambiguous": "字段不存在、归属不明或证据对应多个字段",
    "value_empty": "候选值为空",
    "type_invalid": "候选值不符合字段类型、单位或取值约束",
    "enum_unmapped": "候选值无法匹配字段的允许选项",
    "value_conflict": "与已有值冲突，保留原值",
    "evidence_uncertain": "无法在指定页定位原文",
    "low_confidence": "低于置信度阈值",
    "semantic_uncertain": "模型要求复核",
    "model_disagreement": "复核建议与初次建议不一致",
    "multiple_objects": "同一报告存在多个对象，无法确定目标",
    "cross_report_conflict": "不同报告的候选冲突，无法确定同一对象",
    "report_group_ambiguous": "报告边界不确定",
    "field_dependency_invalid": "依赖字段尚未确定或未满足条件",
    "manual_decision": "保留历史人工裁决",
}


def hold(item, code):
    if code not in item["reasons"]:
        item["reasons"].append(code)
    if item["disposition"] != "reject":
        item["disposition"] = "review"


def problem_for(item):
    codes = item["reasons"]
    return {"code": codes[0], "field_id": item["field_id"], "form_code": item.get("form_code"),
            "candidate": item, "write_blocked": True, "write_skipped": "value_empty" in codes,
            "message": "；".join(MESSAGES.get(code, code) for code in codes)}


def assess(fields, current, proposal, threshold, pages, group, positions, reviewed=None):
    """One outcome per suggestion. Keep even malformed values and missing references."""
    candidates = proposal.get("candidates", [])
    evidence = Counter(evidence_key(x) for x in candidates)
    counts = Counter(x["field_id"] for x in candidates if not is_null_value(x.get("proposed_value")))
    items = []
    for candidate in candidates:
        code = candidate["field_id"]
        field = fields.get(code, {})
        parent = field.get("repeat_group")
        report = group["id"]
        original = current.get("values", {}).get(code)
        if parent:
            key = parent + "#" + report if report else parent
            index = positions.get(key, -1)
            rows = current.get("values", {}).get(parent)
            original = rows[index].get(code) if isinstance(rows, list) and 0 <= index < len(rows) and isinstance(rows[index], dict) else None
        proposed = candidate.get("proposed_value")
        value, error = validate_value(field, proposed) if field else (None, "mapping_ambiguous")
        if is_null_value(proposed):
            error = "value_empty"
        elif candidate.get("outside_catalog"):
            error = "mapping_ambiguous"
        item = {**candidate, "field_label": field.get("label", code), "repeat_group": parent,
                "current_value": original, "final_value": value, "report_id": report if parent else "",
                "source_report": report, "report_title": group.get("title"), "report_pages": group["pages"],
                "instance_id": report if parent else "scalar", "disposition": "auto", "reasons": []}
        items.append(item)
        if error:
            item.update(disposition="reject", reasons=[error])
            continue
        if candidate.get("form_code") != field["form_code"] or evidence[evidence_key(candidate)] > 1:
            hold(item, "mapping_ambiguous")
        if counts[code] > 1:
            hold(item, "multiple_objects")
        if group.get("uncertain"):
            hold(item, "report_group_ambiguous")
        quote = (candidate.get("source_text") or "").strip()
        page = candidate.get("source_page")
        if not quote or (pages is not None and (page not in group["pages"] or quote not in pages.get(page, ""))):
            hold(item, "evidence_uncertain")
        if candidate.get("confidence", 0) < threshold:
            hold(item, "low_confidence")
        if candidate.get("action", "review") == "review":
            hold(item, "semantic_uncertain")
        for reason in candidate.get("issue_codes", []) + proposal.get("issues", []):
            hold(item, reason)
        for review in (reviewed or {}).get("candidates", []):
            if review["field_id"] == code and not same_value(field, value, review.get("proposed_value")):
                hold(item, "model_disagreement")
        if original not in (None, "", [], {}):
            if not same_value(field, value, original):
                hold(item, "value_conflict")
            elif not item["reasons"]:
                item["disposition"] = "consistent"
    return items


def outcomes(items):
    return ([item for item in items if item["disposition"] == "auto"],
            [problem_for(item) for item in items if item["disposition"] in {"review", "reject"}])


def decide(snapshot, current, first, reviewed=None, *, threshold=.75, pages=None):
    group = {"id": "", "pages": list(pages or {})}
    items = assess(field_index(snapshot), current, first, threshold, pages, group, {}, reviewed)
    return outcomes(items)
