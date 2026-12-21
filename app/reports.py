"""Report boundaries and deterministic reconciliation before any case write."""
from collections import defaultdict
import re

from .ai import LLMError, ReportPlan
from .crf import same_value, validate_value


def numbered_lab_candidates(fields, pages):
    """Recover unambiguous unitless results from the OCR's numbered lab table."""
    labels = defaultdict(list)
    for field in fields.values():
        label = field["label"].replace("（", "(").replace("）", ")").strip()
        label = re.sub(r"\([^()]+\)$", "", label).strip()
        labels[label.casefold()].append(field)

    evidence = defaultdict(list)
    for page in pages:
        # This layout preserves the history-column label at the end of each row.
        # Use it as a row boundary so a reference value cannot become a result.
        for row in re.finditer(r"(?:^|(?<=\n))[ \t]*\d+[ \t]*\r?\n([^\r\n]+)\r?\n([^\r\n]+)\r?\n(?:(?![ \t]*历次结果[ \t]*\r?$)[^\r\n]*\r?\n){0,4}[ \t]*历次结果[ \t]*\r?$", page["text"], re.M):
            label, raw = (part.strip() for part in row.groups())
            matches = labels.get(label.casefold(), [])
            if len(matches) != 1:
                continue
            field = matches[0]
            if not field.get("repeat_group") or field.get("unit") or field.get("has_unit") in (True, "Y"):
                continue
            if field.get("data_type") not in {"number", "integer", "float", "decimal", "string", "text", "enum"}:
                continue
            value = raw
            if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?|阴性|阳性|弱阳性", value):
                continue
            converted, error = validate_value(field, value)
            if not error:
                evidence[field["field_id"]].append((page["page"], row.group().strip(), raw, converted))

    by_group = defaultdict(list)
    for code, items in evidence.items():
        field = fields[code]
        page, source_text, raw, value = items[0]
        if any(not same_value(field, value, other[-1]) for other in items[1:]):
            continue
        by_group[field["repeat_group"]].append({
            "field_id": code, "form_code": field["form_code"], "source_page": page,
            "source_text": source_text, "raw_value": raw, "proposed_value": value,
            "confidence": 0.9, "action": "review", "issue_codes": [],
            "reason": "OCR 编号检验行中的项目名唯一对应 CRF 字段，结果通过字段校验",
        })
    # Multiple distinct results must support the same repeat group.
    return [item for items in by_group.values() if len(items) >= 2 for item in items]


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
