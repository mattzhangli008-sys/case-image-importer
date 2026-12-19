"""2026-12-15 改造前的只读决策函数，供对照脚本使用。"""
from collections import defaultdict
from collections import Counter
from app.crf import field_index, validate_value, same_value, canonical_json, is_null_value


def evidence_key(candidate):
    return (candidate.get("source_page"), candidate.get("source_text"), canonical_json(candidate.get("proposed_value")))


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
        if original not in (None, "", [], {}) and not field.get("repeat_group") and not same_value(field, value, original):
            issue("default_overwrite", original=original, adopted_value=value, resolved_by_rule=True)
        chosen = {**item, "current_value": original, "final_value": value, "field_label": field["label"], "repeat_group": field.get("repeat_group")}
        if field_id in final:
            issue("mapping_ambiguous", message="同一报告包含多个字段候选，采用置信度最高的合法值")
        if field_id not in final or chosen.get("confidence", 0) >= final[field_id].get("confidence", 0):
            final[field_id] = chosen
    return list(final.values()), issues


def reconcile_reports(fields, results):
    """Keep repeat rows separate; save a deterministic scalar and flag conflicts."""
    scalar_evidence, scalar_final = defaultdict(list), defaultdict(list)
    final, problems = [], []
    for group, proposal, accepted in results:
        for item in proposal["candidates"]:
            field = fields.get(item["field_id"])
            if field and not field.get("repeat_group"):
                scalar_evidence[item["field_id"]].append({**item, "report_id": group["id"]})
        for item in accepted:
            item = {**item, "report_id": group["id"], "report_title": group["title"], "report_pages": group["pages"]}
            if item.get("repeat_group"):
                final.append(item)
            else:
                scalar_final[item["field_id"]].append(item)
    for code, items in scalar_final.items():
        evidence = scalar_evidence[code]
        values = [validate_value(fields[code], x.get("proposed_value")) for x in evidence]
        cross_report = len({x["report_id"] for x in evidence}) > 1
        conflict = cross_report and (any(err for _, err in values) or any(not same_value(fields[code], values[0][0], v) for v, _ in values[1:]))
        if conflict:
            problems.append({"code": "cross_report_conflict", "field_id": code, "form_code": items[0]["form_code"], "candidates": evidence, "message": "不同报告对此字段的值不一致，已采用置信度最高的合法候选（同分取后页），请复核"})
        chosen = dict(max(items, key=lambda x: (x.get("confidence", 0), x.get("source_page") or 0)))
        if conflict:
            problems[-1]["adopted_value"] = chosen["final_value"]
            problems[-1]["source_page"] = chosen.get("source_page")
        chosen["report_id"] = ""  # Scalars have one value per case, independent of report.
        chosen["report_pages"] = sorted({p for x in items for p in x["report_pages"]})
        final.append(chosen)
    return final, problems
