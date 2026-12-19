"""Check model suggestions against page-local table headers and literal OCR cells."""
from __future__ import annotations

from collections import Counter, defaultdict
import re
from unicodedata import normalize

from .crf import digest, plain_value, validate_value
from .decisions import assess, hold, locate_evidence


def _name(value):
    return normalize("NFKC", value).strip().casefold()


def _field_labels(field):
    label = normalize("NFKC", field["label"]).strip()
    yield label
    yield from field.get("policy", {}).get("concept", [])
    # A trailing uppercase abbreviation is usable only as a whole token.
    # Never strip arbitrary qualifiers or use the declared unit as a label.
    match = re.fullmatch(r"[^()]+\(([A-Z]{2,})\)", label)
    if match and _name(match[1]) != _name(str(field.get("unit") or "")):
        yield match[1]


def _split(line, sep):
    return [cell.strip() for cell in line.split(sep)]


def _header(text, start, line, labels):
    """Never carry headers across blank lines, changes of shape or page boundaries."""
    sep = next((s for s in ("\t", "|", ",") if s in line), None)
    cells = _split(line, sep)
    if len(cells) < 2:
        return None
    for previous in reversed(text[:start].splitlines()):
        parts = _split(previous, sep)
        if len(parts) != len(cells) or not previous.strip():
            break
        names = [_name(p) for p in parts]
        if any(n in labels for n in names):
            if "" in names or len(set(names)) != len(names):
                return None
            return names, cells
        # An unrecognised header or separator must end the preceding table.
        if not any(re.fullmatch(r"[+-]?\d+(?:\.\d+)?", p) for p in parts):
            break
    return None


def _column(field, item, header, labels):
    names, cells = header
    matches = [i for i, name in enumerate(names) if field["field_id"] in labels.get(name, ())]
    if len(matches) != 1:
        return None
    i = matches[0]
    if len(labels[names[i]]) != 1:
        return None
    value, error = validate_value(field, item.get("proposed_value"))
    raw = plain_value(item.get("raw_value"))
    if (error or validate_value(field, cells[i]) != (value, None)
            or raw is not None and str(raw).strip() != cells[i]):
        return None
    return {"header": names[i], "column": i + 1}


def _flag(row, reason):
    for item in row:
        item["issue_codes"] = list(dict.fromkeys([*item.get("issue_codes", []), reason]))


def bind_rows(fields, candidates, group, pages):
    """Use OCR to verify suggestions, never to produce new values or choose a field."""
    result = [dict(x) for x in candidates]
    labels = defaultdict(lambda: defaultdict(set))
    for fid, field in fields.items():
        scope = field.get("repeat_group") or field["form_code"]
        for label in _field_labels(field):
            labels[scope][_name(label)].add(fid)

    groups = defaultdict(list)
    for item in result:
        field = fields.get(item["field_id"])
        if not field or item.get("outside_catalog") or item.get("form_code") != field["form_code"]:
            continue
        # Tables declared by the template have already been checked in coverage_checks.
        if item.get("template_column_checked") or (
                item.get("source_kind") == "table" and item.get("layout", {}).get("row")):
            continue
        parent = field.get("repeat_group")
        if not validate_value(field, item.get("proposed_value"))[1]:
            groups[parent, field["form_code"]].append(item)

    for (parent, form), items in groups.items():
        counts = Counter(x["field_id"] for x in items)
        unkeyed = parent and not fields[items[0]["field_id"]].get("match")
        multiple = unkeyed and max(counts.values()) > 1
        cited = defaultdict(list)
        for item in items:
            page = item.get("source_page")
            if page not in group["pages"]:
                continue
            text = pages.get(page, "")
            quote = (item.get("source_text") or "").strip()
            span = locate_evidence(text, quote)
            if not span:
                continue
            offset = text.index(span)
            start = text.rfind("\n", 0, offset) + 1
            end = text.find("\n", offset + len(span))
            end = len(text) if end < 0 else end
            cited[page, start, end].append(item)

        for (page, start, end), row in cited.items():
            text = pages[page]
            line = text[start:end].rstrip("\r")
            if not line.strip():
                continue
            ids = {x["field_id"] for x in row}
            names = labels[parent or form]
            header = _header(text, start, line, names) if "\n" not in line else None
            # Reject unlabelled multi-value rows even if only one candidate survived.
            numbers = re.findall(r"(?<![\w.])[+-]?\d+(?:\.\d+)?(?![\w.])", line)
            bare = len(numbers) > 1 and re.fullmatch(r"[\d .,|\t+\-]+", line) and re.search(r"[ ,|\t]", line.strip())
            table = (header or bare or "|" in line or (len(numbers) > 1 and "\t" in line)
                     or any(x.get("source_kind") == "table" for x in row))
            shared = (len(ids) > 1 and len({x.get("source_text") for x in row}) == 1
                      and sum(x.get("action") != "review" for x in row) > 1)
            if not (table or multiple or shared):
                continue
            if (not header or len(ids) != len(row) or text.count(line.strip()) != 1
                    or any((x.get("source_text") or "").strip() != line.strip() for x in row)):
                _flag(row, "column_uncertain")
                continue
            columns = [_column(fields[x["field_id"]], x, header, names) for x in row]
            if not all(columns) or (unkeyed and len(ids) < 2):
                _flag(row, "column_uncertain")
                continue
            for item, column in zip(row, columns):
                item["layout"] = {"start": start, "end": end, **column}
                if unkeyed and not item.get("occurrence_id"):
                    item.update(occurrence_id="source-" + digest(
                        [group["id"], parent, page, start, end, line]), mapped_by="source_row")
        if multiple or any(x.get("mapped_by") == "source_row" for x in items):
            _flag([x for x in items if not x.get("occurrence_id")], "multiple_objects")
    return result


def _conflicting_measurement(field, item):
    """Check a single, explicitly labelled quantity. Do not infer a replacement ID."""
    if field.get("data_type") not in {"number", "integer", "float", "decimal"}:
        return False
    unit = field.get("unit")
    if not isinstance(unit, str) or not unit:
        return False
    if item.get("unit") and item["unit"] != unit:
        return True
    quote = normalize("NFKC", item.get("source_text") or "").strip()
    m = re.fullmatch(r"([^\d\s:：,，;；]+)\s*:?\s*([+-]?\d+(?:\.\d+)?)\s*([A-Za-zµμ%°/]+)", quote)
    if not m:
        return False
    name, raw, observed = m.groups()
    if validate_value(field, raw) != (item["final_value"], None):
        return True
    if normalize("NFKC", unit) != observed:
        return True
    # Only compare a like-script explicit source label with the template's
    # name / aliases. A different script may be a long name vs. abbreviation.
    label = normalize("NFKC", field["label"]).replace(unit, "")
    terms = [label, *field.get("policy", {}).get("concept", [])]
    if any(name.casefold() in t.casefold() for t in terms):
        return False
    return (name.isalpha() and any(ch.isalpha() and ch.isascii() == name.isascii()
                                  for ch in label))


def assess_report(fields, current, proposal, threshold, pages, group, positions):
    candidates = bind_rows(fields, proposal["candidates"], group, pages)
    items = assess(fields, current, {**proposal, "candidates": candidates}, threshold, pages, group, positions)
    for item in items:
        if item["disposition"] == "auto" and _conflicting_measurement(fields[item["field_id"]], item):
            hold(item, "semantic_mismatch")
    return items


def protect_prior_writes(fields, items, prior, current, positions):
    """Restrict corrections to the original occurrence, even after a remote edit."""
    from .crf import same_value
    from .write_plan import candidate_key, row_key

    verified, changed_rows = set(), set()
    prior_groups = defaultdict(set)
    for old in prior:
        code = old.get("field_id")
        if code not in fields:
            continue
        verified.add(candidate_key(old))
        parent = fields[code].get("repeat_group")
        if not parent:
            continue
        prior_groups[parent, old.get("source_report") or old.get("report_id")].add(old.get("mapped_by"))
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
        elif parent and not fields[item["field_id"]].get("match"):
            # Never reinterpret report-level or older generated positions as
            # evidence-row positions, or the reverse, during an upgrade.
            prior_modes = prior_groups.get((parent, item["source_report"]), set())
            if prior_modes and prior_modes != {item.get("mapped_by")}:
                hold(item, "multiple_objects")
