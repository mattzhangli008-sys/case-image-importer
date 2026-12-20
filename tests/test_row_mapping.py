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
    ("长度 宽度", "12 8 99", (12, 8)),
    ("长度 长度", "12 8", (12, 8)),
    ("长度 宽度\n", "12 8", (12, 8)),
    ("", "12 8", (12, 8)),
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
    assert all(i["disposition"] == "auto" for i in check(text, rows, uncertain=True))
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
        items = check(header+"\n12 8", rows, snap)
        assert "column_uncertain" in items[0]["reasons"]
        assert items[1]["disposition"] == ("review" if header == "AAA BBB" else "auto")


def test_incomplete_rows_never_become_one_report_record():
    rows = suggestions("12 8", (12,)) + suggestions("15 7", (7,), ("b",))
    items = check("长度 宽度\n12 8\n15 7", rows)
    assert all(item["disposition"] == "auto" for item in items)
    assert len({item["occurrence_id"] for item in items}) == 2


def test_declared_table_and_unit_conflict():
    row = suggestions("12 8", (12, 8))
    row[0]["unit"] = "cm"
    snap = make_template()
    snap["template"][0]["properties"][1]["unit"] = "mm"
    items = check("长度 宽度\n12 8", row, snap)
    assert "semantic_mismatch" in items[0]["reasons"]
    assert items[1]["disposition"] == "auto"


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("header,line,values,accepted", [
    ("长度 宽度", "12 8", (12, 12), "a"),
    ("长度|宽度|上次", "12|8|99", (99, 8), "b"),
    ("长度|宽度|参考", "12|8|99", (12, 99), "a"),
    ("长度|宽度", "12|", (12, 8), "a"),
])
def test_only_failed_cell_is_held(header, line, values, accepted, repeat):
    items = check(header + "\n" + line, suggestions(line, values), make_template(repeat=repeat))
    assert [i["field_id"] for i in items if i["disposition"] == "auto"] == [accepted]
    assert "column_uncertain" in next(i for i in items if i["field_id"] != accepted)["reasons"]


def test_corrected_thickness_reuses_row(runtime):
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = make_template(("长度", "宽度", "厚度"), "abc")
    llm.return_value = dict(candidates=suggestions("12 8 3", (12, 8, 8), "abc"), issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "长度 宽度 厚度\n12 8 3"}):
        p.run(task)
    assert state["values"] == {"f": [{"a": 12, "b": 8}]}
    p.run(task, "saved")
    assert llm.call_count == business.save.call_count == 1
    p.s.apply({"llm_thinking_mode": "smart"})
    llm.return_value = dict(candidates=suggestions("12 8 3", (3,), "c"), issues=[])
    p.run(task, "matching")
    assert state["values"] == {"f": [{"a": 12, "b": 8, "c": 3}]}
    p.run(task, "saved")
    p.run(task, "write")
    assert business.save.call_count == 2


def test_context_disambiguates_repeated_ocr_row():
    text = "宽度 长度\n12 8\n\n长度 宽度\n12 8"
    items = check(text, suggestions("长度 宽度\n12 8", [12, 8]))
    assert all(x["disposition"] == "auto" and x["layout"]["start"] == text.rindex("12") for x in items)
    assert all(x["disposition"] == "review" for x in check(text, suggestions("12 8", [12, 8])))


def test_required_child_and_dependency_remain_mandatory():
    snap = make_template()
    snap["template"][0]["properties"][0]["required"] = "Y"
    assert "required_field_missing" in check("长度 宽度\n12 8", suggestions("12 8", [12]), snap)[0]["reasons"]
    snap = make_template(("长度", "宽度", "厚度"), "abc")
    snap["template"][0]["properties"][1]["depend_on"] = {"field_code": "c", "value": 3}
    items = check("长度 宽度 厚度\n12 8 3", suggestions("12 8 3", [12, 8, 8], "abc"), snap)
    assert items[0]["disposition"] == "auto"
    assert "field_dependency_invalid" in items[1]["reasons"]


def test_page_local_scalar_and_unresolved_event():
    snap = make_template(repeat=False)
    items = check("长度：12\n旧值：8", suggestions("长度：12", [12]) + suggestions("旧值：8", [8], "b"),
                  snap, uncertain=True)
    assert items[0]["disposition"] == "auto"
    assert "report_group_ambiguous" in items[1]["reasons"]


def test_vertical_ocr_requires_numbered_boundaries_and_anchor():
    snap = make_template(("名称", "读数", "量纲"), "abc")
    for f in snap["template"][0]["properties"]:
        if f["code"] != "b":
            f["data_type"] = "string"
    text = "名称\n读数\n量纲\n明细\n7\n甲\n11\n米\n明细\n8\n乙\n22\n米\n明细"
    rows = suggestions("甲 11 米", ("甲", 11, "米"), "abc")
    assert all(i["disposition"] == "auto" for i in check(text, rows, snap, uncertain=True))
    assert all(i["disposition"] == "review" for i in check(text, rows[1:], snap, uncertain=True))
    assert all(i["disposition"] == "review" for i in check(text.replace("8", "9"), rows, snap, uncertain=True))


def test_coordinates_do_not_shift_after_a_blank_column(runtime):
    p, task, business, state, llm = runtime
    snap = make_template(("读数", "名称", "参考"), "abc")
    snap["template"][0]["properties"][1]["data_type"] = "string"
    business.crf_snapshot.return_value = snap
    cells = ["读数", "名称", "参考", "详情", "1", "甲", "88", "详情", "2", "7", "乙", "99", "详情"]
    boxes = [[col*40, row*20, col*40+20, row*20+12]
             for row, cols in enumerate([[1, 2, 3, 4], [0, 2, 3, 4], [0, 1, 2, 3, 4]]) for col in cols]
    ocr = {"text": "\n".join(cells), "pages": [{"res": {"rec_texts": cells, "rec_boxes": boxes}}]}
    llm.return_value = dict(candidates=suggestions("甲 88", (88, "甲", 88), "abc") +
                            suggestions("7 乙 99", (7, "乙", 99), "abc"), issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value=ocr):
        p.run(task)
    assert state["values"] == {"f": [{"b": "甲", "c": 88}, {"a": 7, "b": "乙", "c": 99}]}
    p.run(task, "saved")
    with p.repo.connection() as c:
        c.execute("UPDATE ocr_results SET pages_json=json_set(pages_json,'$[0].details[0].res.rec_boxes[0][0]',5)")
    p.run(task, "saved")
    assert p.task(task)["error_code"] == "saved_inputs_changed"
    business.save.assert_called_once()


def test_duplicate_header_blocks_only_matching_columns():
    items = check("长度 长度 宽度\n12 9 8", suggestions("12 9 8", (12, 8)))
    assert "column_uncertain" in items[0]["reasons"]
    assert items[1]["disposition"] == "auto"


def test_cross_page_repeat_in_uncertain_groups_does_not_append():
    pages = {1: "长度 宽度\n12 8", 2: "长度 宽度\n12 8"}
    for page in pages:
        rows = [dict(x, source_page=page) for x in suggestions("12 8", (12, 8))]
        items = assess_report(field_index(make_template()), {}, dict(candidates=rows), .75,
                              pages, dict(id=str(page), pages=[page], uncertain=True), {})
        assert all("report_group_ambiguous" in x["reasons"] for x in items)


def test_scalar_same_fact_on_two_pages_retains_both_sources():
    fields = field_index(make_template(repeat=False))
    pages = {1: "长度：12", 2: "长度：12"}
    rows = [dict(suggestions(line, (12,))[0], source_page=page) for page, line in pages.items()]
    items = assess_report(fields, {}, dict(candidates=rows), .75, pages, dict(id="g", pages=[1, 2]), {})
    reconcile_candidates(fields, items)
    assert [x["disposition"] for x in items] == ["auto", "duplicate"]
    assert {s["source_page"] for s in items[0]["sources"]} == {1, 2}


def test_same_name_requires_form_evidence():
    snap = make_template(repeat=False)
    snap["template"].append(dict(code="other", name="另一记录", properties=[
        dict(name="长度", code="another", data_type="number")]))
    rows = suggestions("长度：12", [12])
    assert "mapping_ambiguous" in check("长度：12", rows, snap)[0]["reasons"]


def test_blank_on_old_report_survives_new_row_binding(runtime):
    from app import main
    from test_ai_pipeline import review_request
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = make_template()
    llm.return_value = dict(candidates=suggestions("12 8", [12, 8]), issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "长度 宽度\n12 8"}), \
            patch("app.row_mapping._header", return_value=None):
        p.run(task)
    issue = next(i for i in main.fetch_task(task)["issues"] if i["field_id"] == "a")
    main.resolve_issue(task, issue["id"], review_request(issue, "leave_blank"))
    p.run(task, "saved")
    assert state["values"] == {"f": [{"b": 8}]}
    p.run(task, "saved")
    business.save.assert_called_once()


def test_operator_correction_updates_existing_row(runtime):
    from app import main
    from test_ai_pipeline import review_request
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = make_template(("长度", "宽度", "厚度"), "abc")
    llm.return_value = dict(candidates=suggestions("12 8 3", [12, 8, 8], "abc"), issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "长度 宽度 厚度\n12 8 3"}):
        p.run(task)
    issue, = main.fetch_task(task)["issues"]
    assert issue["field_id"] == "c"
    main.resolve_issue(task, issue["id"], review_request(issue, "save", fields=[
        main.ManualField(field_id="c", form_code="f", value=3)]))
    p.run(task, "saved")
    p.run(task, "write")
    assert state["values"] == {"f": [{"a": 12, "b": 8, "c": 3}]}
    assert business.save.call_count == 2
