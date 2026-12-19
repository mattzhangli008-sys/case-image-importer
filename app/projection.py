"""Read-only comparison. Neither projection nor migration produces a write batch."""
from .crf import field_index, plain_value, same_value, validate_value


def compare_records(snapshot, values, old_scalars=None):
    fields = field_index(snapshot)
    mapping = snapshot.get("element_map", {})
    records = {}
    history = {}
    for key, code in mapping.items():
        field = fields[code]
        record = field["policy"]["record"]
        group = field.get("repeat_group")
        if not group:
            continue
        if record not in records:
            records[record] = [{} for _ in values.get(group, [])]
        for source, target in zip(values.get(group, []), records[record]):
            if code in source:
                target[key] = source[code]
        if plain_value((old_scalars or {}).get(key)) not in (None, ""):
            history.setdefault(record, {})[key] = old_scalars[key]

    projections = []
    for src, dst in snapshot.get("import_rules", {}).get("projections", {}).items():
        source, target = fields[mapping[src]], fields[mapping[dst]]
        rows = records[source["policy"]["record"]]
        old = values.get(target["field_id"])
        entry = dict(source=src, target=dst, current=old)
        if len(rows) != 1:
            entry["reason"] = "multiple_instances" if rows else "no_instance"
        elif plain_value(rows[0].get(src)) in (None, ""):
            entry["reason"] = "missing_value"
        else:
            value, error = validate_value(target, rows[0][src])
            if error:
                entry["reason"] = error
            else:
                entry.update(value=value, equal=same_value(target, value, old))
        projections.append(entry)
    return {"details": records, "projections": projections,
            "migration_review": [{"record": name, "values": row, "reason": "verify_identity"}
                                 for name, row in history.items()]}
