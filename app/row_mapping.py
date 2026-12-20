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
    end = start - 1
    while end > 0:
        offset = text.rfind("\n", 0, end) + 1
        previous = text[offset:end]
        parts = _split(previous, sep)
        if len(parts) != len(cells) or not previous.strip():
            break
        names = [_name(p) for p in parts]
        if any(n in labels for n in names):
            if "" in names:
                return None
            return names, cells, offset, end
        # An unrecognised header or separator must end the preceding table.
        if not any(re.fullmatch(r"[+-]?\d+(?:\.\d+)?", p) for p in parts):
            break
        end = offset - 1
    return None


_NUMERIC_TYPES = {"number", "integer", "float", "decimal"}
_TEXT_TYPES = {"string", "text"}


def _typed_target(field, name):
    """Disambiguate typed views of a column. A flag or range is never a result."""
    label = _name(field["label"])
    if field.get("data_type") in _NUMERIC_TYPES and label == "数值" + name:
        return "numeric"
    if field.get("data_type") in _TEXT_TYPES and label.removesuffix("原文") == "定性" + name:
        return "qualitative"
    if label == name + "原文":
        return "raw"
    return None


def _position(field, names, labels, fields=None, cells=None):
    matches = [i for i, name in enumerate(names) if field["field_id"] in labels.get(name, ())]
    if len(matches) != 1:
        return None
    col = matches[0]
    name = names[col]
    peers = labels[name]
    if not fields:
        return col if len(peers) == 1 else None
    cell = cells[col] or ""
    role = _typed_target(field, name)
    if role == "qualitative" and (not cell or re.search(r"\d|[<>≤≥]", cell)):
        return None
    if len(peers) == 1:
        return col
    # A typed field can coexist with a transcript, but never choose between
    # competing fields of the same type, or use an unrecognised alias.
    roles = [_typed_target(fields[fid], name) for fid in peers]
    if role in {"numeric", "qualitative"} and None not in roles and roles.count(role) == 1:
        return col
    return None


def _matches(field, item, cell):
    value, error = validate_value(field, item.get("proposed_value"))
    raw = plain_value(item.get("raw_value"))
    return (not error and validate_value(field, cell) == (value, None)
            and (raw is None or str(raw).strip() == cell))


def _flag(row, reason):
    for item in row:
        item["issue_codes"] = list(dict.fromkeys([*item.get("issue_codes", []), reason]))


def _stacked_labels(fields):
    """Only presentation/type qualifiers. Keep object, time and unit qualifiers."""
    labels = defaultdict(set)
    for field in fields:
        for label in _field_labels(field):
            name = _name(label)
            labels[name].add(field["field_id"])
            alias = re.sub(r"(?:名称)?原文$", "", name)
            if field.get("data_type") in _NUMERIC_TYPES:
                alias = alias.removeprefix("数值")
            elif field.get("data_type") in _TEXT_TYPES:
                alias = alias.removeprefix("定性")
                if alias in {"参考范围", "参考值", "参考区间"}:
                    for term in ("参考范围", "参考值", "参考区间"):
                        labels[term].add(field["field_id"])
            alias = alias.removeprefix("原始")
            if len(alias) >= 2:
                labels[alias].add(field["field_id"])
    return labels


def page_boxes(pages, *, drop_blank=True, scores=None):
    """Only use geometry whose ordered tokens agree with the exact saved OCR."""
    result = {}
    for page in pages:
        details = page.get("details")
        if not isinstance(details, list) or len(details) != 1 or not isinstance(details[0], dict):
            continue
        data = details[0].get("res")
        if not isinstance(data, dict):
            continue
        tokens, boxes = data.get("rec_texts"), data.get("rec_boxes")
        if (not isinstance(tokens, list) or not isinstance(boxes, list) or len(tokens) != len(boxes)
                or not all(isinstance(t, str) for t in tokens)):
            continue
        confidence = data.get("rec_scores")
        if (not isinstance(confidence, list) or len(confidence) != len(tokens)
                or not all(type(v) in (int, float) and 0 <= v <= 1 for v in confidence)):
            confidence = None
        lines = page["text"].splitlines()
        if tokens != lines:
            # Some OCR adapters omit blank tokens in the text but leave their
            # boxes in the geometry. Remove pairs, never shift indices by count.
            if not drop_blank or [t for t in tokens if t.strip()] != lines:
                continue
            boxes = [b for b, t in zip(boxes, tokens) if t.strip()]
            if confidence:
                confidence = [s for s, t in zip(confidence, tokens) if t.strip()]
        if (boxes and all(
                isinstance(b, list) and len(b) == 4 and all(type(v) in (int, float) and 0 <= v < 1e8 for v in b)
                and b[0] < b[2] and b[1] < b[3] for b in boxes)):
            result[page["page"]] = boxes
            if scores is not None and confidence:
                scores[page["page"]] = confidence
    return result


def _column_indices(headers, boxes, start):
    """Map heading slots to original OCR line indices. Leave gaps in place."""
    def band(row):
        return max(b[1] for b in row) < min(b[3] for b in row)

    if (not band(headers) or not band(boxes) or max(b[3] for b in headers) > min(b[1] for b in boxes)
            or any(a[2] > b[0] for a, b in zip(headers, headers[1:]))):
        return None
    aligned = [[] for _ in headers]
    for index, box in enumerate(boxes, start):
        matches = [i for i, h in enumerate(headers)
                   if min(h[2], box[2]) - max(h[0], box[0]) >= min(h[2]-h[0], box[2]-box[0]) / 2]
        for col in matches:
            aligned[col].append(index if len(matches) == 1 else None)
    return [hits[0] if len(hits) == 1 else None for hits in aligned]


def _stacked_rows(text, labels, boxes):
    """Index vertical OCR by a repeated end marker and consecutive row numbers.

    The marker must itself terminate the header. No title, column number,
    separator text or field code is assumed. Never carry a header to another page.
    """
    lines = list(re.finditer(r"^[^\n]*", text, re.M))
    cells = [m.group().strip() for m in lines]
    boundaries = defaultdict(list)
    for i, cell in enumerate(cells[:-1]):
        if cell and not cell.isdecimal() and re.fullmatch(r"[0-9]{1,8}", cells[i+1]):
            boundaries[cell].append(i)
    for marker, indices in boundaries.items():
        if len(indices) < 2:
            continue
        first = indices[0]
        start = next((i for i in range(max(0, first-32), first)
                      if _name(cells[i]) in labels), None)
        if start is None:
            continue
        names = [_name(c) for c in cells[start:first]]
        if (len(set(names) & labels.keys()) < 2 or "" in names or len(set(names)) != len(names)
                or any(n.isdecimal() for n in names)):
            continue
        for k, i in enumerate(indices):
            number = int(cells[i+1])
            if k and number != int(cells[indices[k-1]+1]) + 1:
                break
            if not k and int(cells[indices[1]+1]) != number + 1:
                break
            end = next((j for j in range(i+2, min(len(lines), i+3+len(names)))
                        if cells[j] == marker), None)
            if end is None or (k+1 < len(indices) and end != indices[k+1]):
                break
            values = cells[i+2:end]
            if len(values) < 2 or not all(values):
                continue
            source_lines = None
            if boxes:
                source_lines = _column_indices(boxes[start:first], boxes[i+2:end], i+2)
                if not source_lines:
                    continue
                values = [cells[j] if j is not None else None for j in source_lines]
            elif len(values) != len(names):
                # A text-only row with missing cells cannot establish column positions.
                continue
            yield (lines[i+2].start(), lines[end-1].end()), (
                names, values, lines[start].start(), lines[first].end(), number, source_lines)


def _literal_pair(field, item, quote):
    match = re.fullmatch(r"([^:：\n]+?)\s*[:：]\s*([^\n]+)", quote)
    return (match and _name(match[1]) == _name(field["label"])
            and _matches(field, item, match[2].strip()))


def _section_matches(field, text, start, fields, peers):
    """Use only an adjacent, unambiguous form heading, never a distant title."""
    previous = text[:start].splitlines()
    if not previous:
        return False
    title = _name(previous[-1])
    matching = {fid for fid in peers if title and title in
                {_name(v) for v in fields[fid].get("form_path", [])[:-1]}}
    return matching == {field["field_id"]}


def _unique_form_pairs(fields, items, text, labels, threshold, scope):
    """Identify a single template scope by a set of unique, whole-line pairs."""
    lines = set(text.splitlines())
    headings = {_name(line) for line in lines}
    pairs = {}
    scopes = []
    for item in items:
        field = fields[item["field_id"]]
        label = _name(field["label"])
        if len(labels[label]) < 2:
            continue
        quote = (item.get("source_text") or "").strip()
        if (item.get("action") != "fill" or item.get("issue_codes") or item.get("occurrence_id")
                or item.get("confidence", 0) < threshold or not _literal_pair(field, item, quote)
                or quote not in lines or text.count(field["label"]) != 1):
            continue
        choices = [fields[fid] for fid in labels[label]]
        if (sum((f.get("repeat_group") or f["form_code"]) == scope for f in choices) != 1
                or any(_name(title) in headings for f in choices
                       if (f.get("repeat_group") or f["form_code"]) != scope
                       for title in f.get("form_path", [])[:-1])):
            return set()
        scopes.append({f.get("repeat_group") or f["form_code"] for f in choices})
        pairs[label] = item["field_id"]
    if len(pairs) >= 3 and set.intersection(*scopes) == {scope}:
        return set(pairs.values())
    return set()


def bind_rows(fields, candidates, group, pages, boxes=None, threshold=.75):
    """Separate row identity, column position and observed cell validation."""
    result = [dict(x) for x in candidates]
    labels = defaultdict(lambda: defaultdict(set))
    scopes = defaultdict(list)
    global_labels = defaultdict(set)
    for fid, field in fields.items():
        scope = field.get("repeat_group") or field["form_code"]
        scopes[scope].append(field)
        for label in _field_labels(field):
            labels[scope][_name(label)].add(fid)
            global_labels[_name(label)].add(fid)

    groups = defaultdict(list)
    for item in result:
        field = fields.get(item["field_id"])
        if not field or item.get("outside_catalog") or item.get("form_code") != field["form_code"]:
            continue
        if item.get("numbered_clue"):
            continue
        if item.get("template_column_checked") or (
                item.get("source_kind") == "table" and item.get("layout", {}).get("row")):
            continue
        if not validate_value(field, item.get("proposed_value"))[1]:
            groups[field.get("repeat_group"), field["form_code"]].append(item)

    for (parent, form), items in groups.items():
        counts = Counter(x["field_id"] for x in items)
        unkeyed = parent and not fields[items[0]["field_id"]].get("match")
        multiple = unkeyed and max(counts.values()) > 1
        scope = parent or form
        form_pairs = set()
        if unkeyed and not multiple and not group.get("uncertain") and len(group["pages"]) == 1:
            page = group["pages"][0]
            form_pairs = _unique_form_pairs(fields, [x for x in items if x.get("source_page") == page],
                                            pages.get(page, ""), global_labels, threshold, scope)
        stacked = {}
        vertical = _stacked_labels(scopes[scope])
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
            if "\n" in span and page not in stacked and unkeyed:
                stacked[page] = dict(_stacked_rows(text, vertical, (boxes or {}).get(page)))
            # An adjacent line can disambiguate a repeated row. Accept only
            # when exactly one line of the quote is a data row for this field.
            if "\n" in span and (start, end) not in stacked.get(page, {}):
                options = []
                for match in re.finditer(r"[^\n]+", span):
                    pos = offset + match.start()
                    if (pos and text[pos-1] != "\n") or text[pos+len(match[0]):pos+len(match[0])+1] not in ("", "\n"):
                        continue
                    head = _header(text, pos, match[0], labels[scope])
                    if head and _position(fields[item["field_id"]], head[0], labels[scope]) is not None:
                        options.append((pos, pos+len(match[0])))
                if len(options) == 1:
                    start, end = options[0]
            cited[page, start, end].append((item, span))

        for (page, start, end), citations in cited.items():
            row = [x for x, _ in citations]
            text = pages[page]
            line = text[start:end].rstrip("\r")
            ids = {x["field_id"] for x in row}
            names = labels[scope]
            header = _header(text, start, line, names) if "\n" not in line else None
            stack = stacked.get(page, {}).get((start, end))
            if stack:
                header, names = stack, vertical
            numbers = re.findall(r"(?<![\w.])[+-]?\d+(?:\.\d+)?(?![\w.])", line)
            bare = len(numbers) > 1 and re.fullmatch(r"[\d .,|\t+\-]+", line) and re.search(r"[ ,|\t]", line.strip())
            table = (header or bare or "|" in line or (len(numbers) > 1 and "\t" in line)
                     or any(x.get("source_kind") == "table" for x in row))
            shared = (len(ids) > 1 and len({x.get("source_text") for x in row}) == 1
                      and sum(x.get("action") != "review" for x in row) > 1)
            if not (table or multiple or shared):
                for item, span in citations:
                    field = fields[item["field_id"]]
                    if field["field_id"] in form_pairs:
                        item["form_evidence"] = sorted(form_pairs)
                    elif (not field.get("match") and len(global_labels[_name(field["label"])]) > 1
                            and _literal_pair(field, item, span)
                            and not _section_matches(field, text, start, fields, global_labels[_name(field["label"])])):
                        _flag([item], "mapping_ambiguous")
                    if (not parent and not field.get("depend_on") and not field.get("policy")
                            and len(global_labels[_name(field["label"])]) == 1
                            and text.count(span) == 1 and line.strip() == span.strip()
                            and _literal_pair(field, item, span)):
                        item["page_local"] = True
                continue
            if not header:
                # Two candidates quoting the same sentence are not necessarily
                # two columns. Preserve only independently identifiable text.
                for item, span in citations:
                    field = fields[item["field_id"]]
                    label = field["label"]
                    raw = plain_value(item.get("raw_value"))
                    transcript = (field.get("data_type") in _TEXT_TYPES and isinstance(raw, str)
                                  and raw == plain_value(item.get("proposed_value"))
                                  and len(raw) >= 4 and span.count(raw) == 1
                                  and (label.endswith("原文") or label.endswith("缩写")
                                       and re.fullmatch(r"[A-Z]{2,}", raw)
                                       and "(" + raw + ")" in normalize("NFKC", span)))
                    # Only allow a soft line wrap outside the complete raw
                    # transcript; never join separate tabular cells.
                    wrapped = (transcript and label.endswith("原文") and span.count("\n") == 1
                               and raw in span and any(mark in span for mark in "：，。")
                               and not any(c.isdigit() for c in span.split("\n")[-1]))
                    if (not table and not multiple and text.count(span) == 1
                            and len(global_labels[_name(label)]) == 1
                            and not re.search(r"[|\t]", line) and ("\n" not in line or wrapped)
                            and (transcript or _literal_pair(field, item, span))):
                        continue
                    _flag([item], "column_uncertain")
                continue
            headings, cells, hstart, hend = header[:4]
            for item, span in citations:
                field = fields[item["field_id"]]
                if (text.count(span) != 1 or line.strip() not in span.strip()
                        or (unkeyed and item.get("occurrence_id"))):
                    _flag([item], "column_uncertain")
                    continue
                layout = item["layout"] = {"start": start, "end": end, "header_start": hstart, "header_end": hend}
                if stack:
                    layout["number"] = stack[4]
                if unkeyed:
                    item.update(occurrence_id="source-" + digest(
                        [group["id"], parent, page, start, end, line]), mapped_by="source_row")
                    if any(p != page and (p in group["pages"] or group.get("uncertain"))
                           and ("\n" + line + "\n") in ("\n" + t + "\n") for p, t in pages.items()):
                        _flag([item], "report_group_ambiguous")
                col = _position(field, headings, names, fields if stack else None, cells)
                if col is not None:
                    layout.update(header=headings[col], column=col+1)
                    if (len(global_labels[headings[col]]) > 1
                            and not _section_matches(field, text, hstart, fields, global_labels[headings[col]])):
                        _flag([item], "mapping_ambiguous")
                cell = cells[col] if col is not None else None
                if (stack and (boxes or {}).get(page) and cell and cell.startswith(("*", "＊"))
                        and field["label"].endswith("名称原文") and field.get("data_type") in _TEXT_TYPES
                        and _matches(field, item, cell[1:]) and len(cell) > 2
                        and any(ch.isalpha() for ch in cell[1:])):
                    # Confirm a name stripped of a leading annotation by the
                    # model. Keep the literal annotated name for transcription.
                    item["transcript"] = cell
                if not cell or not (item.get("transcript") or _matches(field, item, cell)):
                    _flag([item], "column_uncertain")
                    continue
                item["cell_verified"] = True
                if stack and stack[5]:
                    layout.update(geometry=True, ocr_index=stack[5][col])
                if (not field.get("depend_on") and not field.get("policy")
                        and (unkeyed or not parent) and len(global_labels[_name(field["label"])]) == 1):
                    item["page_local"] = True
            if unkeyed and not stack:
                present = {x["field_id"] for x in row}
                missing = [f["field_id"] for f in scopes[scope] if f["field_id"] not in present
                           and (idx := _position(f, headings, names)) is not None and cells[idx]]
                if missing:
                    row[0]["missing_columns"] = missing
            if stack:
                # Collapsed line breaks can hide an empty column. A typed
                # value alone cannot identify the object of a numbered row.
                anchors = [x for x in row if x.get("cell_verified")
                           and re.search(r"(?:名称|编号|对象|标识符|\bname|\bid)(?:原文)?$",
                                         fields[x["field_id"]]["label"], re.I)
                           and fields[x["field_id"]].get("data_type") in {"text", "string"}]
                if len(anchors) != 1:
                    _flag(row, "missing_identity")
                else:
                    for item in row:
                        item["row_anchor"] = anchors[0]["field_id"]
        if multiple or unkeyed and any(x.get("mapped_by") == "source_row" for x in items):
            _flag([x for x in items if not x.get("occurrence_id")], "multiple_objects")
    return result


def _unit_spelling(unit):
    """Typographical equivalents only. Preserve prefix case and magnitude."""
    text = normalize("NFKC", unit)
    if text in {"Kg", "kg"}:
        return "kg"
    return re.sub(r"^μ(?=mol(?:/|$))", "u", text)


def _conflicting_measurement(field, item):
    """Check a single, explicitly labelled quantity. Do not infer a replacement ID."""
    if field.get("data_type") not in {"number", "integer", "float", "decimal"}:
        return False
    unit = field.get("unit")
    if not isinstance(unit, str) or not unit:
        return False
    if item.get("unit") and (not isinstance(item["unit"], str)
                             or _unit_spelling(item["unit"]) != _unit_spelling(unit)):
        return True
    quote = normalize("NFKC", item.get("source_text") or "").strip()
    m = re.fullmatch(r"([^\d\s:：,，;；]+)\s*:?\s*([+-]?\d+(?:\.\d+)?)\s*([A-Za-zµμ%°/]+)", quote)
    if not m:
        return False
    name, raw, observed = m.groups()
    if validate_value(field, raw) != (item["final_value"], None):
        return True
    if _unit_spelling(unit) != _unit_spelling(observed):
        return True
    # Only compare a like-script explicit source label with the template's
    # name / aliases. A different script may be a long name vs. abbreviation.
    label = normalize("NFKC", field["label"]).replace(unit, "")
    terms = [label, *field.get("policy", {}).get("concept", [])]
    if any(name.casefold() in t.casefold() for t in terms):
        return False
    return (name.isalpha() and any(ch.isalpha() and ch.isascii() == name.isascii()
                                  for ch in label))


def _row_transcripts(fields, items, pages, boxes, scores, threshold):
    """Propose omitted literal text cells, never new records or inferred values.

    Only a row with a verified object and a second verified column qualifies.
    Re-read from the geometry instead of relying on the model's value order.
    """
    rows = defaultdict(list)
    unbound = set()
    for item in items:
        if item.get("mapped_by") == "source_row" and item.get("row_anchor"):
            rows[item["occurrence_id"]].append(item)
        else:
            unbound.add((item["source_page"], item["field_id"]))

    scopes = defaultdict(list)
    for field in fields.values():
        scopes[field.get("repeat_group")].append(field)
    labels = {key: _stacked_labels(group) for key, group in scopes.items() if key}
    for row in rows.values():
        first = row[0]
        page, parent = first["source_page"], first["repeat_group"]
        if page not in scores or page not in boxes:
            continue
        accepted = [x for x in row if x.get("cell_verified") and x["disposition"] in {"auto", "consistent"}]
        if (len({x["layout"]["column"] for x in accepted}) < 2
                or first["row_anchor"] not in {x["field_id"] for x in accepted}):
            continue
        layout = first["layout"]
        text = pages[page]
        quote = text[layout["start"]:layout["end"]]
        names = [_name(x) for x in text[layout["header_start"]:layout["header_end"]].splitlines()[:-1]]
        start = text.count("\n", 0, layout["start"])
        end = start + len(quote.splitlines())
        header = text.count("\n", 0, layout["header_start"])
        indices = _column_indices(boxes[page][header:header+len(names)], boxes[page][start:end], start)
        if not indices:
            continue
        lines = quote.splitlines()
        cells = [lines[j-start].strip() if j is not None else None for j in indices]
        anchor = next(x for x in accepted if x["field_id"] == first["row_anchor"])
        confidence = scores[page]
        anchor_score = min(anchor["confidence"], confidence[anchor["layout"]["ocr_index"]],
                           confidence[header+anchor["layout"]["column"]-1])
        present = {x["field_id"] for x in row}
        for field in scopes[parent]:
            fid = field["field_id"]
            if (fid in present or (page, fid) in unbound or field.get("data_type") not in _TEXT_TYPES
                    or field.get("policy") or field.get("depend_on") or field.get("projection_only")
                    or field.get("unit") or field.get("options") or field.get("match")
                    or not (field["label"].endswith("原文") or field["label"].startswith("原始"))):
                continue
            col = _position(field, names, labels[parent], fields, cells)
            if col is None or len(labels[parent][names[col]]) != 1 or not cells[col]:
                continue
            score = min(anchor_score, confidence[header+col], confidence[indices[col]])
            if score < threshold:
                continue
            raw = cells[col]
            if (not any(c.isalnum() for c in raw) and raw != "%") or validate_value(field, raw)[1]:
                continue
            incomplete = raw.endswith(("/", "／", "^", "×"))
            yield dict(field_id=fid, form_code=field["form_code"], source_page=page, source_text=quote,
                       source_kind="table", proposed_value=raw, raw_value=raw, action="fill", confidence=score,
                       ocr_cell=True, issue_codes=["ocr_uncertain"] if incomplete else [],
                       reason="原文末尾疑似缺字，请核对原图" if incomplete else "按原文行、表头和坐标补录单元格")


def assess_report(fields, current, proposal, threshold, pages, group, positions, boxes=None, scores=None):
    candidates = bind_rows(fields, proposal["candidates"], group, pages, boxes, threshold)
    items = assess(fields, current, {**proposal, "candidates": candidates}, threshold, pages, group, positions)
    for item in items:
        if item["disposition"] == "auto" and _conflicting_measurement(fields[item["field_id"]], item):
            hold(item, "semantic_mismatch")
    if scores:
        additions = list(_row_transcripts(fields, items, pages, boxes, scores, threshold))
        if additions:
            expanded = {**proposal, "candidates": proposal["candidates"] + additions}
            return assess_report(fields, current, expanded, threshold, pages, group, positions, boxes)
    return items


def recover_permutations(fields, prior, current, positions):
    """Recover closed permutations of previously verified source rows only.

    Each member needs an object anchor plus another verified cell. All
    prior values must match, and the resulting assignment must be unique
    among owned rows. A possible match outside this task blocks relocation.
    """
    from .crf import same_value
    from .write_plan import row_key

    tables = defaultdict(lambda: defaultdict(dict))
    for item in prior:
        fid = item.get("field_id")
        parent = fields.get(fid, {}).get("repeat_group")
        if parent and item.get("mapped_by") == "source_row" and item.get("occurrence_id"):
            tables[parent][row_key(parent, item)][fid] = item
    result = dict(positions)
    for parent, records in tables.items():
        rows = current.get("values", {}).get(parent)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            continue
        owners = {positions[key]: key for key in records if key in positions}
        if len(owners) != len(records):
            continue
        candidates = {}
        for key, cells in records.items():
            if len(cells) < 2 or not any(x.get("row_anchor") == fid for fid, x in cells.items()):
                continue

            def matches(row):
                return all(same_value(fields[fid], x["final_value"], row.get(fid)) for fid, x in cells.items())

            index = positions[key]
            if 0 <= index < len(rows) and matches(rows[index]):
                continue
            hits = {j for j, row in enumerate(rows) if matches(row)}
            if hits and hits <= owners.keys():
                candidates[key] = hits

        # Eliminate positions positively identified by other complete rows.
        # A partial match cannot displace an independently verified full match.
        moves = {}
        while candidates:
            choices = Counter(next(iter(h)) for h in candidates.values() if len(h) == 1)
            fixed = {k: next(iter(h)) for k, h in candidates.items() if len(h) == 1}
            if not fixed:
                break
            claimed = {j for j, count in choices.items() if count == 1}
            for key, index in fixed.items():
                if index in claimed:
                    moves[key] = owners[index]
                del candidates[key]
            for hits in candidates.values():
                hits.difference_update(claimed)
        # Only a closed cycle of verified targets is an actual reordering.
        while moves:
            key = next(iter(moves))
            chain = {}
            while key in moves:
                target = moves.pop(key)
                chain[key] = positions[target]
                key = target
            if key == next(iter(chain)):
                result.update(chain)
    return result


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
