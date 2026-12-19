"""Reconstruct pre-upgrade proposals without submitting OCR or calling a model."""
from collections import Counter, defaultdict

from .crf import canonical_json, field_index


def signature(items):
    keys = ("field_id", "source_page", "source_text", "raw_value", "proposed_value",
            "action", "issue_codes", "confidence", "reason", "unit", "assertion", "source_kind", "date_role")
    return Counter(canonical_json([x.get(k) for k in keys] + [x.get("occurrence_id") or ""]) for x in items)


def restore_proposals(snapshot, pages, groups, runs, prior):
    fields = field_index(snapshot)
    expected = defaultdict(list)
    for item in prior:
        if (item.get("schema_hash"), item.get("schema_version")) != (snapshot["snapshot_hash"], snapshot["version_number"]):
            raise ValueError("旧候选与当前模板不一致，请重试匹配")
        expected[item["source_report"]].append(item)
    page_text = {p["page"]:p["text"] for p in pages}
    result = {}
    for group in groups:
        report = group["id"]
        matches = []
        evidence = {n:page_text.get(n) for n in group["pages"]}
        for run in runs:
            inp = run["input"]
            if (inp.get("report") != group or inp.get("schema", {}).get("snapshot_hash") != snapshot["snapshot_hash"]
                    or inp["schema"].get("version_number") != snapshot["version_number"]
                    or {p["page"]:p["text"] for p in inp["ocr"]["pages"]} != evidence):
                continue
            output = run["output"]
            candidates = []
            for raw in output["candidates"]:
                fid = raw["field_id"]
                form = fields.get(fid, {}).get("form_code", "")
                item = {**raw, "form_code":form}
                if raw.get("form_code") and raw["form_code"] != form:
                    item["issue_codes"] = list(dict.fromkeys([*raw.get("issue_codes", []), "mapping_ambiguous"]))
                if fid not in inp["fields"]:
                    item["outside_catalog"] = True
                candidates.append(item)
            if signature(candidates) == signature(expected[report]):
                matches.append(dict(group=group, candidates=candidates, issues=output.get("issues", [])))
        if not matches or any(x != matches[0] for x in matches):
            raise ValueError("无法还原本轮完整建议，请使用重试匹配")
        result[report] = matches[0]
    if set(expected) - set(result):
        raise ValueError("报告分组已改变，请重试匹配")
    return result
