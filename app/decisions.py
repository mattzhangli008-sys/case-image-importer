"""Conservative decision policy shared by automated and manual entry."""
from __future__ import annotations

from collections import Counter
from .crf import field_index, validate_value, same_value, canonical_json, is_null_value

EXAMINATION_CATEGORIES = {"laboratory", "lab", "检验", "检查", "imaging", "影像", "endoscopy", "内镜", "ultrasound", "超声"}


def deterministic_cross_form_gate(candidate: dict, field: dict | None = None) -> tuple[bool, str | None]:
    """Apply the hard cross-form rules before any model review.

    The source assignment is supplied by the page-assignment stage. A missing
    assignment is unresolved and therefore cannot authorize a write.
    """
    field = field or {}
    source = candidate["source_form_code"] if "source_form_code" in candidate else candidate.get("form_code")
    target = candidate.get("target_form_code") or candidate.get("form_code") or field.get("form_code")
    if not source or not target:
        return False, "page_form_unresolved"
    if source == target:
        return True, None
    if candidate.get("cross_form_review_decision") == "allow" and candidate.get("cross_form_review_candidate_id"):
        return True, None
    source_category = str(candidate.get("source_form_category") or field.get("form_category") or "").lower()
    target_category = str(candidate.get("target_form_category") or field.get("form_category") or "").lower()
    source_phase = candidate.get("source_temporal_phase") or candidate.get("temporal_phase")
    target_phase = candidate.get("target_temporal_phase") or field.get("temporal_phase")
    if source_category in EXAMINATION_CATEGORIES or target_category in EXAMINATION_CATEGORIES:
        return False, "cross_form_forbidden"
    if source_phase or target_phase:
        return False, "cross_form_forbidden"
    # A generic cross-form case may be sent to the dedicated review stage, but
    # it is never implicitly accepted by the deterministic selector.
    return False, "cross_form_review_required"


def select_candidates(snapshot: dict, candidates: list[dict], *, threshold: float = 0.75) -> tuple[list[dict], list[dict]]:
    """Select candidates by form and instance while preserving the full chain.

    This helper is intentionally independent from the business adapter. It is
    suitable for analyze-mode planning and for replaying a decision version.
    """
    fields = field_index(snapshot)
    issues = []
    groups = {}
    for candidate in candidates:
        field = fields.get(candidate.get("field_id"))
        if not field:
            issues.append({"code": "mapping_ambiguous", "candidate": candidate, "write_blocked": True})
            continue
        value, error = validate_value(field, candidate.get("proposed_value"))
        if error or is_null_value(candidate.get("proposed_value")):
            issues.append({"code": error or "value_empty", "candidate": candidate, "write_blocked": True})
            continue
        key = (candidate["field_id"], candidate.get("examination_id") or candidate.get("report_id") or "", candidate.get("temporal_phase") or "")
        groups.setdefault(key, []).append((candidate, value, field))
    selected = []
    for key, entries in groups.items():
        local = [entry for entry in entries if (entry[0].get("source_form_code") or entry[0].get("form_code")) == entry[2].get("form_code")]
        pool = local or entries
        if not local:
            permitted = []
            for entry in pool:
                allowed, reason = deterministic_cross_form_gate(entry[0], entry[2])
                if allowed:
                    permitted.append(entry)
                else:
                    issues.append({"code": reason, "candidate": entry[0], "write_blocked": reason != "cross_form_review_required"})
            pool = permitted
        if not pool:
            continue
        normalized = [entry for entry in pool if all(same_value(entry[2], entry[1], other[1]) for other in pool)]
        if len(normalized) != len(pool):
            issues.append({"code": "same_form_value_conflict", "field_id": key[0], "write_blocked": True, "candidates": [x[0] for x in pool]})
            continue
        chosen = max(pool, key=lambda entry: entry[0].get("confidence", 0))
        if chosen[0].get("confidence", 0) < threshold:
            issues.append({"code": "evidence_uncertain", "candidate": chosen[0]})
        selected.append({**chosen[0], "final_value": chosen[1], "form_code": chosen[2].get("form_code")})
    return selected, issues


def validate_cross_form_review(output: dict, candidates: list[dict], *, existing_values: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Re-check a model's allow decision against the original candidate set."""
    by_id = {str(item.get("candidate_id")): item for item in candidates if item.get("candidate_id") is not None}
    issues = []
    if output.get("decision") != "allow":
        return [], [{"code": "cross_form_review_required", "message": output.get("reason", "跨表单审核未放行")}]
    selected = []
    for candidate_id in output.get("candidate_ids", []):
        item = by_id.get(str(candidate_id))
        if not item:
            issues.append({"code": "cross_form_review_invalid_reference", "candidate_id": candidate_id, "write_blocked": True})
            continue
        field = item.get("field", {})
        allowed, reason = deterministic_cross_form_gate(item, field)
        if allowed:
            selected.append(item)
        else:
            issues.append({"code": reason or "cross_form_forbidden", "candidate": item, "write_blocked": True})
    return selected, issues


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
        source_form = item["source_form_code"] if "source_form_code" in item else item.get("form_code")
        if source_form and source_form != field["form_code"]:
            allowed, gate = deterministic_cross_form_gate(item, field)
            if not allowed:
                issue(gate or "cross_form_forbidden", write_blocked=True, message="来源图片子表单与目标字段不一致，自动链路不跨表单取值")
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
