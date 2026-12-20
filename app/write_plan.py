"""Plan serial writes without splitting repeat rows or field dependencies."""
from collections import defaultdict


def target_key(item):
    """Explicit identities span reports. Keep legacy report slots isolated."""
    ref = item.get("occurrence_id") or ""
    return ("" if ref else item.get("report_id") or "", ref)


def candidate_key(item):
    return item["field_id"], *target_key(item)


def row_key(parent, item):
    report, ref = target_key(item)
    if ref:
        return f"{parent}@{len(ref)}:{ref}"
    return parent + "#" + report if report else parent


def plan_write_batches(fields, candidates, *, scalar_limit=50):
    """Keep one instance atomic; join dependencies before packing scalars."""
    parents = list(range(len(candidates)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def join(left, right):
        parents[root(right)] = root(left)

    rows, by_field, tables = {}, defaultdict(list), {}
    for index, item in enumerate(candidates):
        field = fields.get(item["field_id"], {})
        by_field[item["field_id"]].append(index)
        parent = field.get("repeat_group")
        if parent:
            key = row_key(parent, item)
            if key in rows:
                join(index, rows[key])
            rows[key] = index
            if item.get("mapped_by") == "source_row":
                table = parent, item.get("report_id")
                if table in tables:
                    join(index, tables[table])
                tables[table] = index

    for index, item in enumerate(candidates):
        field = fields.get(item["field_id"], {})
        dependencies = field.get("depend_on") or []
        if isinstance(dependencies, dict):
            dependencies = [dependencies]
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                continue
            for other in by_field.get(dependency.get("field_code"), []):
                target = candidates[other]
                target_field = fields.get(target["field_id"], {})
                # A scalar prerequisite applies to all rows. A row child can
                # only satisfy a dependency in that same occurrence.
                if not target_field.get("repeat_group") or (
                    target_field.get("repeat_group") == field.get("repeat_group")
                    and target_key(target) == target_key(item)
                ):
                    join(index, other)

    components = defaultdict(list)
    for index, item in enumerate(candidates):
        components[root(index)].append(item)

    batches, scalar_pending = [], {}
    for component in components.values():
        has_rows = any(fields.get(item["field_id"], {}).get("repeat_group") for item in component)
        forms = {fields.get(item["field_id"], {}).get("form_code", item.get("form_code", "")) for item in component}
        if has_rows or len(forms) != 1:
            # Use source order for new rows even when the model emits columns
            # or old pending items out of order. Existing positions stay pinned.
            if all(x.get("mapped_by") == "source_row" for x in component):
                component.sort(key=lambda x: (x.get("source_page") or 0, x.get("layout", {}).get("start", 0)))
            batches.append(component)
            continue
        form = next(iter(forms))
        pending = scalar_pending.setdefault(form, [])
        if pending and len(pending) + len(component) > scalar_limit:
            batches.append(pending[:])
            pending.clear()
        pending.extend(component)
        if len(pending) >= scalar_limit:
            batches.append(pending[:])
            pending.clear()
    batches.extend(batch for batch in scalar_pending.values() if batch)
    return sorted(batches, key=lambda batch: min(item.get("source_page") or 0 for item in batch))
