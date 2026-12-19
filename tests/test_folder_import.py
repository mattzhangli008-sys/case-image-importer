"""Regression coverage for the exported v9 suggestion format, with synthetic data."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from app import main
from app.crf import field_index, validate_value
from app.decisions import locate_evidence
from test_ai_pipeline import runtime, snapshot, proposal


@pytest.mark.parametrize("raw, expected", [
    ({"key":"M","label":"Male"}, "M"),
    ({"key":"F","label":"Male"}, None),
    ({"key":"F","label":"female"}, None),
    ({"key":"Other","label":"Male"}, None),
    ({"key":"F","label":"Male","value":"M"}, None),
    ({"key":"M"}, None),
])
def test_catalog_option_object(raw, expected):
    field = field_index(snapshot())["sex"]
    assert validate_value(field,raw) == (expected, None if expected else "enum_unmapped")


def test_multiselect_options_are_all_checked():
    field = field_index(snapshot())["flags"]
    assert validate_value(field, field["options"]) == ("A,B", None)
    assert validate_value(field, field["options"][0]) == ("A", None)
    assert validate_value(field, [field["options"][0],{"key":"B","label":"Alpha"}])[1] == "enum_unmapped"


def test_layout_changes_do_not_replace_numbers_or_units():
    assert locate_evidence("日期：\n2026-01-02", "日期：2026-01-02") == "日期：\n2026-01-02"
    assert locate_evidence("row\n2.1\tu", "row 2.1 u") == "row\n2.1\tu"
    for text,quote in [("row\n21","row 2.1"),("value 2 1","value 21"),
                       ("row\n-2","row 2"),("row\n- 2","row -2"),
                       ("row\n2 cm","row 2 mm"),("row 2 0.1","row 20.1")]:
        assert locate_evidence(text,quote) is None


def test_local_ocr_warning_does_not_hold_other_fields(runtime):
    p, task, business, state, llm = runtime
    llm.return_value["issues"] = [{"code":"ocr_uncertain","field_id":"sex","message":"unclear"}]
    p.run(task)
    assert state["values"] == {"age":56}


def test_prompt_upgrade_preserves_prior_report_positions(runtime):
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = snapshot(repeat=True)

    @contextmanager
    def render(path):
        yield [(path,1),(path,2)]

    def model(phase, inputs):
        if phase == "group_reports":
            return {"reports":[dict(title="report",pages=[1,2],uncertain=False)]}
        return proposal()

    p.render = render
    with patch("app.pipeline.LLMClient.propose", side_effect=model):
        p.run(task)
    with p.repo.connection() as c:
        c.execute("UPDATE ai_runs SET prompt_version='previous'")
    with patch("app.pipeline.LLMClient.propose",return_value=proposal()) as rerun:
        p.run(task,"matching")
    assert [x.args[0] for x in rerun.call_args_list] == ["suggest"]
    assert state["values"] == {"form":[{"age":56}]}
    assert business.save.call_count == 1
    with p.repo.connection() as c:
        c.execute("UPDATE ocr_results SET pages_json=json_remove(pages_json,'$[1]')")
    p.run(task,"matching")
    assert p.task(task)["error_code"] == "report_group_ambiguous"
    assert business.save.call_count == 1


def test_changed_case_stops_before_rematch(runtime):
    p,task,business,state,llm = runtime
    llm.return_value = proposal(action="review")
    p.run(task)
    business.patient.return_value = None
    p.run(task,"matching")
    business.create_patient.assert_not_called()
    assert p.task(task)["error_code"] == "patient_lookup_ambiguous"


@pytest.mark.parametrize("notice", [
    "identity_uncertain", "identity_conflict", "patient_mismatch",
    {"code": "identity_uncertain", "message": "No header"},
])
def test_patient_folder_is_authoritative(runtime, notice):
    p, task, business, state, llm = runtime
    llm.return_value = proposal(action="review", issue_codes=["identity_uncertain"])
    llm.return_value["issues"] = [notice]
    p.run(task)
    assert state["values"] == {"age": 56}
    assert p.task(task)["status"] == "succeeded"
    assert business.patient.call_args.args[1] == "0001"


def test_saved_mode_reuses_original_candidates_without_ai_or_overwrite(runtime):
    p, task, business, state, llm = runtime
    llm.return_value = proposal()
    llm.return_value["issues"] = ["identity_uncertain"]
    # Simulate an older task whose original model output is still available.
    with patch("app.decisions.issue_applies", return_value=True):
        p.run(task)
    assert not state["values"]
    with p.repo.connection() as c:
        c.execute("DELETE FROM saved_proposals")
    with patch("app.pipeline.LLMClient.propose", side_effect=AssertionError), patch(
            "app.pipeline.OCRAdapter.extract", side_effect=AssertionError):
        main.retry_saved_task(task)
        p.run(task, p.task(task)["processing_mode"])
        assert state["values"] == {"age":56}
        assert p.task(task)["imported_field_count"] == 1
        p.run(task, "saved")
        state["values"]["age"] = 44
        p.run(task, "saved")
        assert state["values"]["age"] == 44
        state["values"].clear()
        p.run(task, "saved")
        assert not state["values"]
    business.save.assert_called_once()


def test_saved_mode_requires_same_template_and_ocr(runtime):
    p, task, business, state, llm = runtime
    p.run(task)
    business.crf_snapshot.return_value = snapshot(repeat=True)
    p.run(task, "saved")
    assert p.task(task)["error_code"] == "schema_changed"
    business.crf_snapshot.return_value = snapshot()
    with p.repo.connection() as c:
        c.execute("UPDATE ocr_results SET pages_json=json_set(pages_json,'$[0].text','changed')")
    p.run(task, "saved")
    assert p.task(task)["error_code"] == "saved_inputs_changed"
    business.save.assert_called_once()
