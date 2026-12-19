"""Plan serial writes without splitting repeat rows or field dependencies."""
from collections import defaultdict


def candidate_key(item):
    return item["field_id"], item.get("report_id") or ""


def plan_write_batches(fields, candidates, *, scalar_limit=50):
    """Keep one report row atomic; join dependencies before packing scalars."""
    parents = list(range(len(candidates)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def join(left, right):
        parents[root(right)] = root(left)

    rows, by_field = {}, defaultdict(list)
    for index, item in enumerate(candidates):
        field = fields.get(item["field_id"], {})
        by_field[item["field_id"]].append(index)
        parent = field.get("repeat_group")
        if parent:
            key = parent, item.get("report_id") or ""
            if key in rows:
                join(index, rows[key])
            rows[key] = index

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
                # only satisfy a dependency in that same report occurrence.
                if not target_field.get("repeat_group") or (
                    target_field.get("repeat_group") == field.get("repeat_group")
                    and (target.get("report_id") or "") == (item.get("report_id") or "")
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
