"""Generic OCR tables. All candidates are synthetic, with no patient or project IDs."""
from unittest.mock import patch

import pytest

from app.crf import build_snapshot, field_index
from app.reports import reconcile_candidates
from app.row_mapping import assess_report
from test_ai_pipeline import runtime


def make_template(labels=("长度", "宽度"), codes=("a", "b"), repeat=True):
    props = [dict(code=code, name=name, data_type="number", item_belong="测量值")
             for code, name in zip(codes, labels)]
    return build_snapshot({"code": "dr", "version_number": "1"}, {}, [
        dict(code="f", name="记录", data_type="array" if repeat else "",
             show_type="row" if repeat else "group", properties=props[::-1])
    ], [])


def suggestions(line, values, codes=("a", "b")):
    return [dict(field_id=code, form_code="f", source_text=line, source_page=1,
                 raw_value=str(value), proposed_value=value, confidence=.99, action="fill")
            for code, value in zip(codes, values)]


def check(text, rows, snap=None, uncertain=False):
    fields = field_index(snap or make_template())
    items = assess_report(fields, {}, {"candidates": rows}, .75, {1: text},
                          dict(id="doc", pages=[1], uncertain=uncertain), {})
    reconcile_candidates(fields, items)
    return items


@pytest.mark.parametrize("labels,codes,sep", [
    (("长度", "宽度"), ("a", "b"), " "),
    (("收缩压", "舒张压"), ("x79", "y91"), "\t"),
    (("左眼", "右眼"), ("left", "right"), "|"),
])
def test_reordered_template_and_reversed_columns_through_retry(runtime, labels, codes, sep):
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = make_template(labels, codes)
    text = sep.join(labels[::-1])
    rows = []
    for pair in [(12, 8), (7, 7)]:
        line = sep.join(map(str, pair[::-1]))
        text += "\n" + line
        rows += suggestions(line, pair, codes)
    llm.return_value = dict(candidates=rows, issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": text, "pages": []}):
        p.run(task)
    assert state["values"] == {"f": [dict(zip(codes, pair)) for pair in [(12, 8), (7, 7)]]}
    catalog = llm.call_args.args[1]["fields"]
    assert [catalog[k]["label"] for k in codes] == list(labels)
    assert all(catalog[k]["record_name"] == "记录 / 测量值" for k in codes)
    calls = business.save.call_count
    p.run(task, "saved")
    p.run(task, "write")
    assert business.save.call_count == calls
    assert p.task(task)["imported_field_count"] == 4


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("header,line,values", [
    ("长度 宽度", "12 8", (8, 12)),
    ("长度 宽度", "12 8", (8,)),
    ("长度 宽度", "12 8", (12, 12)),
    ("长度 宽度", "12 8 99", (12, 8)),
    ("长度 长度", "12 8", (12, 8)),
    ("长度 宽度\n", "12 8", (12, 8)),
    ("", "12 8", (12, 8)),
    ("长度|宽度|上次", "12|8|99", (99, 8)),
    ("长度|宽度", "12||8", (12, 8)),
    ("长度 宽度\n12 8", "12 8", (12, 8)),
])
def test_unproven_columns_are_never_auto(header, line, values, repeat):
    items = check(header + "\n" + line, suggestions(line, values), make_template(repeat=repeat))
    assert all(x["disposition"] == "review" and "column_uncertain" in x["reasons"] for x in items)


def test_reverse_mapping_blocked_on_initial_and_saved_pass(runtime):
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = make_template()
    rows = suggestions("12 8", (8, 12)) + suggestions("15 7", (7, 15))
    llm.return_value = dict(candidates=rows, issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "长度 宽度\n12 8\n15 7"}):
        p.run(task)
    p.run(task, "saved")
    assert p.task(task)["status"] == "needs_review"
    business.save.assert_not_called()
    assert not state["values"]


def test_independent_tables_and_uncertain_group():
    rows = suggestions("12 8", (12, 8)) + suggestions("7 15", (15, 7))
    text = "长度 宽度\n12 8\n宽度 长度\n7 15"
    items = check(text, rows)
    assert [i["layout"]["column"] for i in items] == [1, 2, 2, 1]
    assert all(i["disposition"] == "auto" for i in items)
    assert all("report_group_ambiguous" in i["reasons"] for i in check(text, rows, uncertain=True))
    assert all(i["disposition"] != "auto" for i in check(text, rows, make_template(("长度", "长度"))))


def test_header_does_not_leak_to_next_page_or_short_quotes():
    rows = suggestions("12 8", (12, 8))
    items = assess_report(field_index(make_template()), {}, dict(candidates=rows), .75,
                          {1: "12 8", 2: "长度 宽度"}, dict(id="doc", pages=[2, 1]), {})
    assert all("column_uncertain" in x["reasons"] for x in items)
    for x in rows:
        x["source_text"] = x["raw_value"]
    assert all("column_uncertain" in x["reasons"] for x in check("长度 宽度\n12 8", rows))


def test_previous_unverified_profile_never_retried_as_approved(runtime):
    p, task, business, state, llm = runtime
    p.run(task)
    with p.repo.connection() as c:
        c.execute("""UPDATE field_candidates SET decision='validated',
                     proposal_json=json_set(proposal_json,'$.mapping_version','retired')
                     WHERE task_id=?""", (task,))
    state["values"].clear()
    p.run(task, "write")
    business.save.assert_called_once()
    assert p.task(task)["error_code"] == "mapping_ambiguous"


def test_template_abbreviation_must_be_unique_and_cannot_be_unit_or_timepoint():
    rows = suggestions("12 8", (12, 8))
    good = make_template(("指标甲（AAA）", "指标乙（BBB）"))
    assert all(x["disposition"] == "auto" for x in check("AAA BBB\n12 8", rows, good))
    for header, labels in [("AAA BBB", ("甲（AAA）", "乙（AAA）")),
                           ("D1 BBB", ("甲（D1）", "乙（BBB）")),
                           ("MM BBB", ("甲（MM）", "乙（BBB）"))]:
        snap = make_template(labels)
        snap["template"][0]["properties"][1]["unit"] = "mm"
        assert all("column_uncertain" in x["reasons"] for x in check(header+"\n12 8", rows, snap))


def test_incomplete_rows_never_become_one_report_record():
    rows = suggestions("12 8", (12,)) + suggestions("15 7", (7,), ("b",))
    items = check("长度 宽度\n12 8\n15 7", rows)
    assert all("column_uncertain" in item["reasons"] for item in items)


def test_declared_table_and_unit_conflict():
    row = suggestions("12 8", (12, 8))
    row[0]["unit"] = "cm"
    snap = make_template()
    snap["template"][0]["properties"][1]["unit"] = "mm"
    items = check("长度 宽度\n12 8", row, snap)
    assert "semantic_mismatch" in items[0]["reasons"]
    assert "missing_fact" in items[1]["reasons"]
