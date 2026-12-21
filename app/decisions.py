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


def decide(snapshot: dict, current: dict, first: dict, reviewed: dict | None = None, *, threshold=0.75, pages=None) -> tuple[list[dict], list[dict]]:
    """Persist the best legal candidate; uncertainty remains an open UI issue."""
    fields = field_index(snapshot)
    candidates = first.get("candidates", [])
    evidence = Counter(evidence_key(x) for x in candidates)
    reviews = {}
    for candidate in (reviewed or {}).get("candidates", []):
        reviews.setdefault(candidate["field_id"], []).append(candidate)
    final, issues = {}, []
    multi_form = len({x["form_code"] for x in candidates}) > 1
    for candidate in candidates:
        item = dict(candidate)
        field_id = item["field_id"]
        field = fields.get(field_id)
        def issue(code, **extra):
            issues.append({"code": code, "field_id": field_id, "form_code": item.get("form_code"), "candidate": dict(item), **extra})
        if not field:
            issue("mapping_ambiguous", write_blocked=True, message="目标字段不存在，该字段未提交，保留原文供查看")
            continue
        if item.get("form_code") != field["form_code"]:
            issue("mapping_ambiguous", message="按 CRF 中字段的真实子表单归属录入", adopted_form_code=field["form_code"])
            item["form_code"] = field["form_code"]
        original = current.get("values", {}).get(field_id)
        if field.get("repeat_group"):
            original = [row.get(field_id) for row in current.get("values", {}).get(field["repeat_group"], []) if isinstance(row, dict)]
        value, error = validate_value(field, item.get("proposed_value"))
        valid_reviews = []
        for review in reviews.get(field_id, []):
            converted, err = validate_value(field, review.get("proposed_value"))
            if not err:
                valid_reviews.append((review, converted))
        converged = any(not error and same_value(field, value, v) for _, v in valid_reviews)
        # Keep the initial value when review agrees; otherwise prefer the latest
        # review's highest-confidence legal suggestion. Never invent a value.
        if valid_reviews and not converged:
            review, value = max(valid_reviews, key=lambda x: x[0].get("confidence", 0))
            issue("model_disagreement", message="模型意见不一致，采用复核中置信度最高的合法值", adopted_value=value)
            item = {**item, **review, "form_code": field["form_code"]}
            error = None
        if is_null_value(item.get("proposed_value")):
            issue("value_empty", write_skipped=True, message="最终候选值为 null，该候选已跳过，不录入")
            continue
        if error:
            reason = "候选值无法匹配字段的允许选项" if error == "enum_unmapped" else "候选值不符合字段类型、单位或取值约束"
            issue(error, write_blocked=True, message=reason + "，该字段未提交")
            continue
        if pages is not None and (item.get("source_page") not in pages or item.get("source_text", "").strip() not in pages.get(item.get("source_page"), "")):
            issue("evidence_uncertain", message="原文证据未精确对应，已采用合法建议值，请复核")
        if multi_form or evidence[evidence_key(candidate)] > 1 or not first.get("primary_form_code") or first.get("primary_form_code") != item["form_code"]:
            issue("mapping_ambiguous", message="存在表单映射提示，按明确字段 ID 录入")
        if item.get("issue_codes") or first.get("issues") or item.get("action") == "review" or item.get("confidence", 0) < threshold:
            issue("semantic_uncertain", message="建议仍有不确定性，已尽可能录入，请复核", adopted_value=value)
        old_empty = original is None or original == "" or original == [] or original == {}
        if not old_empty and not field.get("repeat_group") and not same_value(field, value, original):
            issue("existing_nonempty_protected", original=original, proposed_value=value,
                  write_blocked=True, message="已有非空值受到保护，自动流程不会覆盖")
            continue
        chosen = {**item, "current_value": original, "final_value": value, "field_label": field["label"], "repeat_group": field.get("repeat_group")}
        if field_id in final:
            issue("mapping_ambiguous", message="同一报告包含多个字段候选，采用置信度最高的合法值")
        if field_id not in final or chosen.get("confidence", 0) >= final[field_id].get("confidence", 0):
            final[field_id] = chosen
    return list(final.values()), issues
