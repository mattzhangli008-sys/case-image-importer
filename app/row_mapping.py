"""Match result cells and measurement axes to versioned template fields."""
from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
import json
from pathlib import Path
import re

from .crf import digest

NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
CELL = re.compile(rf"([<>=≤≥]?)\s*({NUMBER})")
RANGE = re.compile(rf"(?:[≤≥<>]\s*{NUMBER}|{NUMBER}\s*[-–~～]\s*{NUMBER})")


@lru_cache(maxsize=1)
def profiles():
    registry = {}
    for path in sorted(Path(__file__).with_name("profiles").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["snapshot_hash"] in registry:
            raise ValueError("重复的模板提取配置")
        registry[data["snapshot_hash"]] = data
    return registry


def profile_for(snapshot, fields):
    config = profiles().get(snapshot.get("snapshot_hash"))
    if not config:
        return None
    columns = config["columns"]
    required = set(columns.values()) | set(config["measurements"])
    required.update(k for group in config["dimensions"] + config["shared_sets"] for k in group)
    if not required <= fields.keys():
        raise ValueError("提取配置与字段目录不一致")
    parents = {fields[k].get("repeat_group") for k in columns.values()}
    if not all(parents) or len(parents) != 1 or len(set(columns.values())) != len(columns):
        raise ValueError("结果列必须属于同一重复组且不可重复")
    return config


def numbered_rows(text, config):
    """A full header establishes order. A repeated last-column label closes each row."""
    lines = list(re.finditer(r"[^\r\n]+", text))
    cells = [m.group().strip() for m in lines]
    header = config["header"]
    start = None
    for index, cell in enumerate(cells):
        if cell != header[-1]:
            continue
        if cells[max(0,index+1-len(header)):index+1] == header:
            start = index + 1
            continue
        if start is None:
            continue
        first, start = start, index + 1
        row = cells[first:index]
        if not 3 <= len(row) <= 6 or not row[0].isdigit():
            continue
        serial, name, raw, *extra = row
        if not name or name.startswith(("[", "【")) or name.endswith((":", "：")):
            continue
        if not any(ch.isalpha() for ch in name):
            continue
        numeric = CELL.fullmatch(raw)
        if not numeric and raw not in config["qualitative"]:
            continue
        values = {"name":name}
        if numeric:
            op, result = numeric.groups()
            values["number"] = result
            if op:
                values["operator"] = op
        else:
            values["text"] = raw
        if extra and extra[0] in config["units"]:
            values["unit"] = extra.pop(0)
        if extra and (RANGE.fullmatch(extra[0]) or extra[0] in config["qualitative"] or
                      (not numeric and any(ch.isalpha() for ch in extra[0]) and "/" in extra[0])):
            values["reference"] = extra[0]
        yield int(serial), values, text[lines[first].start():lines[index].end()]


def _fact(fields, fid, value, page, quote, ref, layout):
    return dict(field_id=fid, form_code=fields[fid]["form_code"], proposed_value=value, raw_value=value,
                source_page=page, source_text=quote, confidence=1.0, issue_codes=[], action="append_occurrence",
                occurrence_id=ref, layout=layout, source_kind="table", mapped_by="ocr_row")


def _overlap(previous, rows):
    # Restarting at 1 usually denotes another sample. Require a continuing
    # numbered run and multiple matching names and current results.
    if not previous or not rows or rows[0][0] <= min(previous):
        return False
    streak, last = 0, None
    for serial, values, _ in rows:
        before = previous.get(serial)
        if before and all(before.get(k) == values.get(k) for k in ("name","number","text","operator")):
            streak = streak + 1 if last == serial - 1 else 1
            if streak >= 3:
                return True
            last = serial
    return False


def table_facts(config, fields, group, pages):
    """Keep each numbered result atomic. Match overlapping continuation pages by row."""
    output, seen, covered = [], {}, set()
    columns = config["columns"]
    panel = 0
    for page in sorted(group["pages"]):
        rows = list(numbered_rows(pages.get(page, ""), config))
        if not rows:
            continue
        covered.add(page)
        if not _overlap(seen, rows):
            panel += 1
            seen = {}
        for serial, values, quote in rows:
            prior = seen.get(serial)
            if prior:
                # Different OCR renderings of the same overlapping cells must
                # not be spliced. Keep the first complete reading and its source.
                if any(values.get(k) != prior.get(k) for k in ("name","number","text","operator")):
                    continue
                values = {k:v for k,v in values.items() if k not in prior or prior[k] == v}
            seen.setdefault(serial, values)
            ref = "row-" + digest([group["id"], panel, serial, values["name"]])
            for role, value in values.items():
                layout = dict(row=serial, column=role, panel=panel)
                output.append(_fact(fields, columns[role], value, page, quote, ref, layout))
    return output, covered


def _measure(config, fields, item, group, pages):
    """Recover an explicitly named measurement, never borrow a neighbouring number."""
    from .decisions import locate_evidence
    page = item["source_page"]
    quote = (item.get("source_text") or "").strip()
    if not locate_evidence(pages.get(page, ""), quote):
        return [item]
    targets = {word: key for key, words in config["measurements"].items() for word in words}
    names = sorted([*targets, *config["detail_only"]], key=len, reverse=True)
    pattern = r"(?:^|[：:，,；;\s])[*＊]?(" + "|".join(map(re.escape, names)) + r")\s*[:：]?\s*(" + NUMBER + r")\s*([^\s，,；;]*)"
    matches = list(re.finditer(pattern, quote))
    if len(matches) != 1:
        return [{**item, "issue_codes":[*item.get("issue_codes", []), "semantic_mismatch"]}]
    name, raw, unit = matches[0].groups()
    target = targets.get(name)
    expected = fields[target].get("unit") if target else None
    observed = config["unit_aliases"].get(unit, unit)
    if not target or (expected and unit and observed != expected):
        # No dedicated compatible field: preserve the literal item and its
        # paired result in the template's detail record instead.
        ref = "inline-" + digest([group["id"], name, quote])
        cells = dict(name=name, number=raw)
        if unit and (unit in config["units"] or unit in config["unit_aliases"]
                     or re.fullmatch(r"[×μµa-zA-Z%/][0-9a-zA-Zμµ×^/%.]*", unit)):
            cells["unit"] = unit
        elif unit:
            return [{**item, "issue_codes":[*item.get("issue_codes", []), "semantic_mismatch"]}]
        return [dict(_fact(fields, config["columns"][role], value, page, quote, ref,
                           dict(column=role)), mapped_from=item["field_id"]) for role,value in cells.items()]
    return [{**item, "field_id":target, "form_code":fields[target]["form_code"], "raw_value":raw,
             "proposed_value":raw, "mapped_from":item["field_id"], "mapped_by":"named_measurement"}]


def _axes(config, fields, item):
    quote = item.get("source_text") or ""
    for axes in config["dimensions"]:
        if item["field_id"] not in axes:
            continue
        # Bind by axis order, even when two axes have the same numeric value.
        pattern = r"(\d+(?:\.\d+)?)\s*(mm|cm)?\s*[×*xX]\s*(\d+(?:\.\d+)?)\s*(mm|cm)?(?:\s*[×*xX]\s*(\d+(?:\.\d+)?)\s*(mm|cm)?)?"
        hits = list(re.finditer(pattern, quote))
        if len(hits) > 1:
            return {**item, "issue_codes":[*item.get("issue_codes", []), "multiple_objects"]}
        if not hits:
            return item
        pairs = hits[0].groups()
        i = axes.index(item["field_id"]) * 2
        units = {u for u in pairs[1::2] if u}
        unit = pairs[i+1] or (next(iter(units)) if len(units) == 1 else None)
        if (not pairs[i] or not unit or fields[item["field_id"]].get("unit") != "mm"
                or re.match(r"\s*[-–~～]", quote[hits[0].end():])):
            return {**item, "issue_codes":[*item.get("issue_codes", []), "semantic_mismatch"]}
        number = Decimal(pairs[i]) * (10 if unit == "cm" else 1)
        return {**item, "proposed_value":str(number), "mapped_by":"axis", "layout":{"axis":i//2}}
    return item


def align_proposal(config, fields, group, pages, proposal):
    """Prefer directly located cells to unconstrained scalar model suggestions."""
    if not config:
        return proposal
    facts, covered = table_facts(config, fields, group, pages)
    detail = fields[config["columns"]["name"]]["repeat_group"]
    mapped = []
    for raw in proposal.get("candidates", []):
        item = dict(raw)
        fid = item["field_id"]
        field = fields.get(fid)
        if not field or item.get("outside_catalog") or field["form_code"] != item.get("form_code"):
            mapped.append(item)
            continue
        if item["source_page"] in covered and (field.get("repeat_group") == detail or fid in config["measurements"]):
            # Original suggestions are retained in ai_runs; the source table
            # is authoritative here, including results the model never returned.
            continue
        if fid in config["measurements"]:
            mapped.extend(_measure(config, fields, item, group, pages))
        else:
            mapped.append(_axes(config, fields, item))
    for item in mapped:
        field = fields.get(item["field_id"], {})
        label = field.get("label")
        if label in config["shared_labels"]:
            item["evidence_role"] = label
        for shared in config["shared_sets"]:
            if item["field_id"] in shared:
                item["evidence_role"] = shared[0]
    return {**proposal, "candidates":mapped + facts}


def assess_report(fields, current, proposal, threshold, pages, group, positions, config=None):
    """Common entry for online matching, saved proposals and offline simulation."""
    from .decisions import assess, hold
    prepared = align_proposal(config, fields, group, pages, proposal)
    items = assess(fields, current, prepared, threshold, pages, group, positions)
    if not config:
        return items
    context = set(config["context"])
    facts = {(x["repeat_group"], x.get("occurrence_id")) for x in items
             if x["disposition"] in {"auto", "consistent"} and x["field_label"] not in context}
    for item in items:
        if (item.get("repeat_group") and item["field_label"] in context
                and (item["repeat_group"], item.get("occurrence_id")) not in facts):
            hold(item, "missing_fact")
        item["mapping_version"] = config["version"]
    return items


def protect_prior_writes(fields, items, prior, current, positions):
    """Restrict corrections to the original occurrence, even after a remote edit."""
    from .crf import same_value
    from .decisions import hold
    from .write_plan import candidate_key, row_key

    verified, evidence, changed_rows = set(), set(), set()
    for old in prior:
        code = old.get("field_id")
        if code not in fields:
            continue
        verified.add(candidate_key(old))
        evidence.add((code, old.get("source_report"), old.get("source_page"), old.get("source_text")))
        parent = fields[code].get("repeat_group")
        if not parent:
            continue
        key = row_key(parent, old)
        index = positions.get(key, -1)
        rows = current.get("values", {}).get(parent)
        if (not isinstance(rows, list) or not 0 <= index < len(rows) or not isinstance(rows[index], dict)
                or not same_value(fields[code], old.get("final_value"), rows[index].get(code))):
            changed_rows.add(key)

    for item in items:
        if item["disposition"] != "auto":
            continue
        parent = item.get("repeat_group")
        if candidate_key(item) in verified or (parent and row_key(parent, item) in changed_rows):
            hold(item, "value_conflict")
        elif (item.get("mapped_from"), item.get("source_report"), item.get("source_page"),
              item.get("source_text")) in evidence:
            item["disposition"] = "duplicate"
