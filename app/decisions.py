"""Conservative decision policy shared by automated and manual entry."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
import re
from .crf import field_index, validate_value, same_value, canonical_json, is_null_value, plain_value, resolve_position


def evidence_key(candidate):
    return (candidate.get("occurrence_id"), candidate.get("source_page"), candidate.get("source_text"), canonical_json(candidate.get("proposed_value")))


def disputed_codes(snapshot: dict, current: dict, proposal: dict, threshold: float) -> list[str]:
    fields = field_index(snapshot)
    codes = [x["code"] if isinstance(x, dict) else x for x in proposal.get("issues", [])]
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
    "missing_identity": "缺少可靠实例编号或证据不符",
    "missing_fact": "缺少该记录要求的有效事实",
    "semantic_mismatch": "来源、概念、单位或原文与模板规则不一致",
    "projection_only": "兼容或派生字段仅供对照",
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


def issue_applies(reason, code, ref):
    if isinstance(reason, dict):
        if reason.get("code") not in {"missing", "field_uncertain"} or not reason.get("field_id"):
            return True
        return reason["field_id"] == code and (not reason.get("occurrence_id") or reason["occurrence_id"] == ref)
    # Only the documented, low-risk missing-field notice may narrow its scope.
    prefix, _, target = reason.partition(":")
    return prefix != "missing" or not target or target == code


def has_token(text, token):
    return bool(re.search(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", text))


def policy_checks(item, field, quote):
    spec = field.get("policy", {})
    if field.get("projection_only") or spec.get("role") == "derived":
        hold(item, "projection_only")
    if field.get("repeat_group") and item.get("occurrence_id") and not field.get("match"):
        # Unconfigured summaries cannot identify a cross-document object.
        hold(item, "missing_identity")
    if field.get("match") == "explicit":
        ref = item.get("occurrence_id")
        parts = [ref]
        if len(field["key_fields"]) > 1:
            try:
                parts = json.loads(ref or "")
            except ValueError:
                parts = []
        if (not ref or not isinstance(parts, list) or len(parts) != max(1, len(field["key_fields"]))
                or any(not isinstance(p, str) or not p.strip() or not has_token(quote, p) for p in parts)
                or len(parts) == 1 and re.fullmatch(r"\d{4}[-/.年]?\d{1,2}[-/.月]?\d{1,2}日?", ref)):
            hold(item, "missing_identity")
        elif field["field_id"] in field["key_fields"]:
            if str(plain_value(item["final_value"])) != parts[field["key_fields"].index(field["field_id"])]:
                hold(item, "missing_identity")
    if not spec:
        return
    sources = spec.get("allowed_sources")
    raw = plain_value(item.get("raw_value"))
    if (sources and item.get("source_kind") not in sources
            or any(spec.get(k) and spec[k] != item.get(k) for k in ("assertion", "date_role", "unit"))
            or spec.get("unit") and not has_token(quote, spec["unit"])
            or spec.get("concept") and not any(has_token(quote, term) for term in spec["concept"])
            or any(term in quote for term in spec.get("exclude", []))
            or spec.get("exact") and (raw is None or not has_token(quote, str(raw))
                                      or not same_value(field, item["final_value"], raw))):
        hold(item, "semantic_mismatch")


def assess(fields, current, proposal, threshold, pages, group, positions, reviewed=None):
    """One outcome per suggestion. Keep even malformed values and missing references."""
    candidates = proposal.get("candidates", [])
    def slot(x):
        return x["field_id"], (x.get("occurrence_id") or "").strip() if fields.get(x["field_id"], {}).get("repeat_group") else ""
    by_evidence = defaultdict(list)
    for suggestion in candidates:
        by_evidence[evidence_key(suggestion)].append(suggestion)
    counts = Counter(slot(x) for x in candidates if not is_null_value(x.get("proposed_value")))
    items = []
    for candidate in candidates:
        code = candidate["field_id"]
        field = fields.get(code, {})
        parent = field.get("repeat_group")
        report = group["id"]
        ref = slot(candidate)[1]
        if len(field.get("key_fields", [])) > 1 and ref:
            try:
                ref = canonical_json(json.loads(ref))
            except ValueError:
                pass
        original = current.get("values", {}).get(code)
        invalid_target = False
        if parent:
            try:
                index = resolve_position(field, {"report_id": report, "occurrence_id": ref}, current, positions)
                index = -1 if index is None else index
            except ValueError:
                index, invalid_target = -1, True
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
                "occurrence_id": ref, "instance_id": (ref or report) if parent else "scalar", "disposition": "auto", "reasons": []}
        items.append(item)
        if error:
            item.update(disposition="reject", reasons=[error])
            continue
        shared = field.get("policy", {}).get("shared_evidence")
        peers = by_evidence[evidence_key(candidate)]
        ambiguous = len(peers) > 1 and not all(
            (ref and slot(x) == slot(candidate)) or
            (shared and fields.get(x["field_id"], {}).get("policy", {}).get("shared_evidence") == shared)
            for x in peers)
        if candidate.get("form_code") != field["form_code"] or ambiguous:
            hold(item, "mapping_ambiguous")
        if counts[slot(candidate)] > 1 and not ref:
            hold(item, "multiple_objects")
        if group.get("uncertain"):
            hold(item, "report_group_ambiguous")
        quote = (candidate.get("source_text") or "").strip()
        if invalid_target:
            hold(item, "missing_identity")
        policy_checks(item, field, quote)
        page = candidate.get("source_page")
        if not quote or (pages is not None and (page not in group["pages"] or quote not in pages.get(page, ""))):
            hold(item, "evidence_uncertain")
        if candidate.get("confidence", 0) < threshold:
            hold(item, "low_confidence")
        if candidate.get("action", "review") == "review":
            hold(item, "semantic_uncertain")
        for reason in candidate.get("issue_codes", []) + proposal.get("issues", []):
            if issue_applies(reason, code, ref):
                hold(item, reason["code"] if isinstance(reason, dict) else reason)
        for review in (reviewed or {}).get("candidates", []):
            if slot(review) == slot(candidate) and not same_value(field, value, review.get("proposed_value")):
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
