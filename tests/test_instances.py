"""Template-driven occurrence acceptance tests with synthetic objects."""
from app.crf import build_changes


def test_one_report_two_targets_reordered_retry():
    fields = {key: dict(field_id=key, data_type="number", repeat_group="g",
                        parent_definition={"show_type": "row"}) for key in ("a", "b")}
    items = [dict(field_id=key, report_id="R", occurrence_id=ref, final_value=value)
             for ref, key, value in [("X", "a", 12), ("Y", "a", 18), ("Y", "b", 6), ("X", "b", 8)]]
    changes, positions = build_changes(fields, items, {})
    assert changes == {"g": [{"a": 12, "b": 8}, {"a": 18, "b": 6}]}
    retry = [dict(item, report_id="other") for item in reversed(items)]
    assert build_changes(fields, retry, {"values": changes}, positions) == (changes, positions)


def test_independent_event_groups_and_summary_do_not_coalesce():
    counts = {"group_a":3, "group_b":2, "group_c":2, "group_d":3, "summary":1}
    fields = {g:dict(field_id=g, repeat_group=g+"_rows", data_type="string",
                     parent_definition={"show_type":"row"}) for g in counts}
    items = [dict(field_id=g, occurrence_id=f"object-{i}", report_id="common", final_value="same")
             for g, count in counts.items() for i in range(count)]
    changes, positions = build_changes(fields, items, {})
    assert {g:len(changes[g+"_rows"]) for g in counts} == counts
    assert build_changes(fields, items[::-1], {"values":changes}, positions)[0] == changes
