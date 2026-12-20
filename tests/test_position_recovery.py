"""Regression tests use synthetic data, changed field order and arbitrary identifiers."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from app.crf import build_snapshot, field_index
from app.reports import reconcile_candidates
from app.row_mapping import assess_report, page_boxes
from test_ai_pipeline import runtime
from test_row_mapping import make_template, suggestions


def grid():
    # A blank value box has been omitted from the text. The last column
    # repeats as an action label. The reference column comes before the result.
    props = [dict(code=k, name=label, data_type=kind) for k, label, kind in [
        ("z", "原始单位", "string"), ("r", "参考范围原文", "string"),
        ("b", "定性读数原文", "string"), ("a", "物料名称原文", "string"),
        ("q", "读数原文", "string"), ("v", "数值读数", "number")]]
    snap = build_snapshot(dict(code="sample", version_number="1"), {}, [
        dict(code="f", name="测量表", data_type="array", show_type="row", properties=props)], [])
    matrix = [
        [None, "参考值", "物料", "读数", "单位", "明细"],
        ["3", "高", "物料甲", "高", None, "明细"],
        ["4", "7-15", "*物料乙", "9", "克", "明细"],
        ["5", "80", "物料丙", "11", "米", "明细"],
    ]
    values, boxes = [], []
    for n, row in enumerate(matrix):
        for j, cell in enumerate(row):
            if cell is not None or (n, j) == (1, 4):
                values.append(cell or "")
                boxes.append([j*50, n*30, j*50+30, n*30+15])
    res = dict(rec_texts=values, rec_boxes=boxes, rec_scores=[.96] * len(values))
    page = dict(page=1, text="\n".join(x for x in values if x), details=[dict(res=res)])
    candidates = (suggestions("80 物料丙 11 米", ["物料丙", 11], "av") +
                  suggestions("高 物料甲 高", ["物料甲", "高", "高"], "abr") +
                  suggestions("7-15 *物料乙 9 克", ["物料乙", 9], "av"))
    return snap, page, candidates


def check_grid(snap, page, candidates, issues=()):
    fields = field_index(snap)
    scores = {}
    boxes = page_boxes([page], scores=scores)
    items = assess_report(fields, {}, dict(candidates=candidates, issues=list(issues)), .75,
                          {1: page["text"]}, dict(id="doc", pages=[1], uncertain=True), {}, boxes, scores)
    reconcile_candidates(fields, items)
    return {(x.get("layout", {}).get("number"), x["field_id"]): x for x in items}


def test_coordinates_preserve_order_and_distinguish_tied_cells(runtime):
    p, task, business, state, llm = runtime
    snap, page, candidates = grid()
    business.crf_snapshot.return_value = snap
    llm.return_value = dict(candidates=candidates, issues=[{"code": "missing", "field_id": "a"}])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": page["text"], "pages": page["details"]}):
        p.run(task)
    assert state["values"] == {"f": [
        {"a": "物料甲", "b": "高", "r": "高"},
        {"a": "*物料乙", "v": 9, "r": "7-15", "z": "克"},
        {"a": "物料丙", "v": 11, "r": "80", "z": "米"}]}
    p.run(task, "saved")
    p.run(task, "write")
    assert p.task(task)["imported_field_count"] == 11
    assert llm.call_count == business.save.call_count == 1


def test_row_notice_does_not_erase_independent_rows():
    snap, page, candidates = grid()
    candidates[0]["issue_codes"] = ["field_uncertain"]
    notice = dict(code="field_uncertain", field_id="a", message="‘物料丙’对应对象待核")
    items = check_grid(snap, page, candidates, [notice])
    assert items[5, "a"]["disposition"] == "review"
    assert items[5, "v"]["disposition"] == "review"
    assert (5, "r") not in items
    assert items[4, "a"]["disposition"] == items[3, "a"]["disposition"] == "auto"
    assert items[3, "a"]["report_notices"] == [notice]
    ref = items[4, "a"]["occurrence_id"]
    items = check_grid(snap, page, candidates, [dict(code="missing", field_id="a", occurrence_id=ref)])
    assert "missing" in items[4, "a"]["reasons"]
    assert items[3, "a"]["disposition"] == "auto"


@pytest.mark.parametrize("case", ["bad_score", "no_score", "shift", "bad_count", "rejected", "unit_conflict"])
def test_supplement_never_overrides_a_hold_or_loses_alignment(case):
    snap, page, candidates = grid()
    data = page["details"][0]["res"]
    idx = data["rec_texts"].index("克")
    if case == "bad_score":
        data["rec_scores"][idx] = .74
    elif case == "no_score":
        del data["rec_scores"]
    elif case == "shift":
        data["rec_boxes"][idx] = data["rec_boxes"][idx-1]
    elif case == "bad_count":
        data["rec_texts"].remove("")
    else:
        item, = suggestions("7-15 *物料乙 9 克", ["千克" if case == "unit_conflict" else "克"], "z")
        if case == "rejected":
            item["action"] = "review"
        candidates.append(item)
    items = check_grid(snap, page, candidates)
    assert not any(x.get("ocr_cell") and k == (4, "z") for k, x in items.items())
    assert (4, "z") not in items or items[4, "z"]["disposition"] != "auto"
    if case != "bad_count":
        assert items[3, "r"]["disposition"] == "auto"


def test_reference_cannot_fill_result_and_numeric_cannot_fill_qualitative():
    snap, page, candidates = grid()
    candidates[1].update(proposed_value=80, raw_value="80")
    candidates += suggestions("7-15 *物料乙 9 克", ["9"], "b")
    items = check_grid(snap, page, candidates)
    assert "column_uncertain" in items[5, "v"]["reasons"]
    assert "column_uncertain" in items[4, "b"]["reasons"]
    assert items[4, "v"]["disposition"] == "auto"
    assert not any(x.get("ocr_cell") for (n, _), x in items.items() if n == 5)


def test_changed_remote_position_during_fill_is_not_used(runtime):
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = make_template()
    llm.return_value = dict(candidates=suggestions("12 8", [12], "a") + suggestions("13 7", [13], "a"), issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "长度 宽度\n12 8\n13 7"}):
        p.run(task)
    assert state["values"] == {"f": [{"a": 12}, {"a": 13}]}
    llm.return_value = dict(candidates=suggestions("12 8", [8], "b") + suggestions("13 7", [7], "b"), issues=[])
    p.s.apply({"llm_thinking_mode": "deep"})
    original = p.save_verified

    def reorder(*args, **kwargs):
        state["values"]["f"].reverse()
        return original(*args, **kwargs)

    with patch.object(p, "save_verified", side_effect=reorder) as save:
        p.run(task, "matching")
    save.assert_called_once()
    assert state["values"] == {"f": [{"a": 13}, {"a": 12}]}
    business.save.assert_called_once()


def test_local_fragments_must_contain_each_value_in_order():
    snap = make_template(("位置原文",), "s")
    snap["template"][0]["properties"][0]["data_type"] = "string"
    fields = field_index(snap)
    text = "第一处为左侧边缘。其余无。第二处为右侧前方。"
    for value, wanted in [("左侧边缘；右侧前方", "auto"), ("右侧前方；左侧边缘", "review"),
                          ("左侧边缘；右侧后方", "review"), ("左侧边缘；右侧前方；右侧后方", "review")]:
        rows = suggestions("第一处为左侧边缘...第二处为右侧前方", [value], "s")
        item, = assess_report(fields, {}, dict(candidates=rows), .75, {1: text}, dict(id="g", pages=[1]), {})
        assert item["disposition"] == wanted
        if wanted == "auto":
            assert all(text[r["start"]:r["end"]] == r["text"] for r in item["ocr_fragments"])


def test_whole_line_label_intersection_must_select_one_form():
    forms = []
    for i, names in enumerate([["编号", "发出日期", "接收日期"], ["编号", "发出日期"], ["接收日期", "编号"]]):
        props = [dict(code=f"k{i}{j}", name=name, data_type="string") for j, name in enumerate(names)]
        forms.append(dict(code=f"f{i}", name=f"分类{i}", data_type="array", properties=props))
    rows = [dict(field_id=f"k0{j}", form_code="f0", source_page=1, source_text=f"{f['name']}：V{j}",
                 proposed_value=f"V{j}", raw_value=f"V{j}", confidence=.98, action="fill")
            for j, f in enumerate(forms[0]["properties"])]
    text = "\n".join(x["source_text"] for x in rows)
    for mode in ("unique", "competing", "other_title", "repeated"):
        nodes = deepcopy(forms)
        if mode == "competing":
            nodes[1]["properties"].append(dict(code="z", name="接收日期", data_type="string"))
        page = ("分类1\n" if mode == "other_title" else "") + text + ("\n编号：V3" if mode == "repeated" else "")
        fields = field_index(build_snapshot(dict(code="test", version_number="1"), {}, nodes, []))
        items = assess_report(fields, {}, dict(candidates=rows), .75, {1: page}, dict(id="g", pages=[1]), {})
        assert all(i["disposition"] == ("auto" if mode == "unique" else "review") for i in items)


@pytest.mark.parametrize("timing", ["before_matching", "before_write", "edited"])
def test_anchored_swap_requires_a_closed_permutation(runtime, timing):
    p, task, business, state, llm = runtime
    snap, page, candidates = grid()
    business.crf_snapshot.return_value = snap
    llm.return_value = dict(candidates=candidates, issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": page["text"], "pages": page["details"]}), \
            patch("app.row_mapping._row_transcripts", return_value=[]):
        p.run(task)
    rows = state["values"]["f"]
    assert rows[1:] == [{"a": "*物料乙", "v": 9}, {"a": "物料丙", "v": 11}]
    original = p.save_verified

    def late_swap(*args, **kwargs):
        if timing == "before_write":
            rows.reverse()
        return original(*args, **kwargs)

    if timing == "edited":
        rows[1]["v"] = 7
    if timing != "before_write":
        rows[1], rows[2] = rows[2], rows[1]
    with patch.object(p, "save_verified", side_effect=late_swap):
        p.run(task, "saved")
    if timing == "edited":
        assert state["values"]["f"][1:] == [{"a": "物料丙", "v": 11}, {"a": "*物料乙", "v": 7}]
        assert business.save.call_count == 1
    else:
        result = {r["a"]: r for r in state["values"]["f"]}
        assert len(state["values"]["f"]) == len(result) == 3
        assert result["*物料乙"] == {"a": "*物料乙", "v": 9, "r": "7-15", "z": "克"}
        assert result["物料丙"] == {"a": "物料丙", "v": 11, "r": "80", "z": "米"}
        assert business.save.call_count == 2
    calls = business.save.call_count
    p.run(task, "saved")
    assert business.save.call_count == calls and llm.call_count == 1


@pytest.mark.parametrize("raw,unit,expected", [
    ("质量：12Kg", "kg", "auto"), ("浓度：12μmol/L", "umol/L", "auto"),
    ("浓度：12mmol/L", "umol/L", "review"), ("质量：12mg", "Mg", "review"),
    ("质量：12kg", "g", "review"), ("浓度：12μmol/L", "kg", "review"),
])
def test_unit_spelling_never_changes_magnitude_or_label(raw, unit, expected):
    snap = make_template((raw[:2],), "q", repeat=False)
    snap["template"][0]["properties"][0]["unit"] = unit
    item, = assess_report(field_index(snap), {}, dict(candidates=suggestions(raw, [12], "q")), .75,
                          {1: raw}, dict(id="g", pages=[1]), {})
    assert item["disposition"] == expected
    assert item["final_value"] == 12


def test_changed_scores_cannot_be_replayed_as_same_ocr(runtime):
    p, task, business, state, llm = runtime
    snap, page, candidates = grid()
    business.crf_snapshot.return_value = snap
    llm.return_value = dict(candidates=candidates, issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": page["text"], "pages": page["details"]}):
        p.run(task)
    with p.repo.connection() as c:
        c.execute("UPDATE ocr_results SET pages_json=json_set(pages_json,'$[0].details[0].res.rec_scores[0]',0.1)")
    p.run(task, "saved")
    assert p.task(task)["error_code"] == "saved_inputs_changed"
    assert llm.call_count == business.save.call_count == 1


def test_two_indistinguishable_anchored_records_are_not_reassigned():
    from app.row_mapping import recover_permutations
    from app.write_plan import row_key
    snap, _, _ = grid()
    fields = field_index(snap)
    prior, positions = [], {}
    for j, name in enumerate(["甲", "甲", "乙", "丙"]):
        for code, value in [("a", name), ("v", 7)]:
            item = dict(field_id=code, mapped_by="source_row", occurrence_id=str(j), row_anchor="a",
                        final_value=value)
            prior.append(item)
            positions[row_key("f", item)] = j
    current = {"values": {"f": [{"a": name, "v": 7} for name in ["乙", "丙", "甲", "甲"]]}}
    assert recover_permutations(fields, prior, current, positions) == positions


def test_labeled_list_requires_exact_values_and_no_intervening_date():
    snap = make_template(("位置原文",), "s")
    snap["template"][0]["properties"][0]["data_type"] = "string"
    fields = field_index(snap)
    quote = "位置原文：左侧边缘 右侧前方"
    rows = suggestions(quote, ["左侧边缘；右侧前方"], "s")
    for gap, expected in [("页脚", "auto"), ("2025-12-05", "review"), ("另一页\n\n", "review")]:
        text = "位置原文：左侧边缘\n" + gap + "\n右侧前方"
        item, = assess_report(fields, {}, dict(candidates=rows), .75, {1: text}, dict(id="g", pages=[1]), {})
        assert item["disposition"] == expected


def test_truncated_transcript_is_isolated():
    snap, page, candidates = grid()
    page["text"] = page["text"].replace("克", "克/")
    data = page["details"][0]["res"]
    data["rec_texts"][data["rec_texts"].index("克")] = "克/"
    for candidate in candidates:
        candidate["source_text"] = candidate["source_text"].replace("克", "克/")
    items = check_grid(snap, page, candidates)
    assert items[4, "z"]["reasons"] == ["ocr_uncertain"]
    assert items[4, "v"]["disposition"] == items[4, "r"]["disposition"] == "auto"
