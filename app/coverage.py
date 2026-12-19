"""Evaluate only template-defined topics and locate labelled OCR table cells."""
from .crf import canonical_json, validate_value


def table_candidates(table, pages, mapping, fields):
    """Require a complete unambiguous header on each page. Never infer column order."""
    split = table.separator
    required = set(table.key_columns + table.history_columns) | set(table.value_columns)
    for page in pages:
        header = None
        for number, line in enumerate(page["text"].splitlines(), 1):
            cells = [s.strip() for s in line.split(split)]
            if required.intersection(cells):
                header = cells if required <= set(cells) and len(set(cells)) == len(cells) else None
                continue
            if not header or len(cells) != len(header):
                continue
            row = dict(zip(header, cells))
            parts = [row[k] for k in table.key_columns]
            if not all(parts):
                continue
            ref = parts[0] if len(parts) == 1 else canonical_json(parts)
            for column, element in table.value_columns.items():
                field = fields[mapping[element]]
                raw = row[column]
                if not raw:
                    continue
                value, error = validate_value(field, raw)
                yield dict(field_id=field["field_id"], form_code=field["form_code"],
                           raw_value=raw, proposed_value=raw if error else value,
                           source_page=page["page"], source_text=line, occurrence_id=ref,
                           action="review" if error else "append_occurrence",
                           confidence=1, issue_codes=[], source_kind="table",
                           layout={"row": number, "column": header.index(column) + 1,
                                   "header": column, "history": table.history_columns})


def coverage_checks(snapshot, fields, group, pages, result, recover):
    from .template_rules import Topic

    mapping = snapshot["element_map"]
    candidates = result["candidates"]
    for name, raw in snapshot["import_rules"].get("topics", {}).items():
        topic = Topic.model_validate(raw)
        ids = [mapping[k] for k in topic.fields]
        hits = [dict(page=p["page"], line=n, text=line)
                for p in pages for n, line in enumerate(p["text"].splitlines(), 1)
                if any(term in line for term in topic.triggers)]
        if hits and topic.table:
            cells = list(table_candidates(topic.table, pages, mapping, fields))
            # An OCR suggestion for a mapped column must agree with that cell,
            # even if a different (historical) column contains its proposed value.
            controlled = {mapping[e] for e in topic.table.value_columns.values()}
            from .crf import same_value
            for item in candidates:
                if item["field_id"] not in controlled:
                    continue
                item["template_column_checked"] = True
                if not any(
                        cell["field_id"] == item["field_id"]
                        and cell["source_page"] == item["source_page"]
                        and cell["occurrence_id"] == item.get("occurrence_id")
                        and same_value(fields[item["field_id"]], cell["proposed_value"], item.get("proposed_value"))
                        for cell in cells):
                    item.setdefault("issue_codes", []).append("column_uncertain")
            candidates.extend(cells)
        def missing():
            return [fid for fid in ids if not any(
                item["field_id"] == fid and not item.get("outside_catalog") and
                not validate_value(fields[fid], item.get("proposed_value"))[1]
                for item in candidates)]

        absent = missing()
        requested = []
        if hits and absent and not topic.table:
            requested = absent
            recover(name, requested)
        absent = missing()
        yield dict(topic=name, report_id=group["id"], fields=ids, fragments=hits,
                   requested=requested, missing=absent,
                   status="no_evidence" if not hits else "missing" if absent else "covered")
