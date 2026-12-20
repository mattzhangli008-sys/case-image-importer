"""Synthetic, offline cases for selective review and its write boundary."""
import json
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.ai import LLMClient, LLMError
from app.config import Settings
from test_ai_pipeline import runtime, proposal, snapshot


def enable(runtime, **kwargs):
    p, task, b, state, llm = runtime
    p.s.apply(dict(llm_thinking_mode="smart", **kwargs))
    return p, task, b, state, llm


def events(p, kind):
    with p.repo.connection() as db:
        return [json.loads(x[0]) for x in db.execute("SELECT payload_json FROM events WHERE kind=?", (kind,))]


def test_config_defaults_and_legacy_migration(runtime, monkeypatch):
    monkeypatch.delenv("IMPORT_LLM_ENABLE_THINKING", raising=False)
    monkeypatch.delenv("IMPORT_LLM_THINKING_MODE", raising=False)
    assert Settings.from_env().llm_thinking_mode == "smart"
    monkeypatch.setenv("IMPORT_LLM_ENABLE_THINKING", "true")
    assert Settings.from_env().llm_thinking_mode == "deep"
    client = TestClient(main.app)
    for enabled, mode in ((True, "deep"), (False, "off")):
        assert client.put("/api/config", json={"llm_enable_thinking": enabled}).json()["llm_thinking_mode"] == mode
    options = dict(llm_thinking_mode="smart", llm_review_budget_min=7, llm_review_effort="low",
                   llm_review_objects=False, llm_review_coverage=False, llm_review_conflicts=False)
    assert client.put("/api/config", json=options).status_code == 200
    s = Settings()
    s.apply(main.repo.load_settings())
    assert all(s.public()[k] == v for k, v in options.items())
    for bad in ({"llm_thinking_mode":"fast"}, {"llm_review_budget_min":-1}, {"llm_review_effort":"x"}):
        assert client.put("/api/config", json=bad).status_code == 422
    assert client.get("/api/config").json()["llm_thinking_mode"] == "smart"


@pytest.mark.parametrize("base,key,on,off", [
    ("http://test:1234/v1", "reasoning_effort", "low", "none"),
    ("http://test:11434/v1", "think", True, False),
    ("https://dashscope.aliyuncs.com/v1", "enable_thinking", True, False),
    ("https://api.deepseek.com/v1", "thinking", {"type":"enabled"}, {"type":"disabled"}),
])
def test_phase_controls_and_timeout(base, key, on, off):
    client = LLMClient(Settings(llm_model="test", llm_provider="local" if base.startswith("http:") else "cloud",
                                llm_api_key="test", llm_base_url=base, llm_thinking_mode="smart", llm_review_effort="low"))
    response = httpx.Response(200, request=httpx.Request("POST", base), json={"choices":[{"message":{"content":"{}"}}]})
    client.review_remaining = 4
    with patch("app.ai.httpx.post", return_value=response) as post:
        for phase in ("group_reports", "route_forms", "route_fields", "suggest", "dispute", "suggest"):
            client.complete_json(system="JSON", user={}, phase=phase)
            args = post.call_args.kwargs
            assert args["json"][key] == (on if phase == "dispute" else off)
            assert args["timeout"].read == (4 if phase == "dispute" else 600)


def test_cache_is_separate_across_strategies(runtime):
    p, task, _, _, llm = runtime
    for mode in ("off","off","smart","smart","deep","deep"):
        p.s.apply({"llm_thinking_mode":mode})
        p.ai_run(task, LLMClient(p.s), "suggest", 0, {"fields":{}})
    assert llm.call_count == 3
    assert [x["effort"] for x in events(p, "ai.suggest.completed")] == ["none","none","high"]


def test_smart_simple_skips_dispute(runtime):
    p, task, _, state, llm = enable(runtime)
    p.run(task)
    assert state["values"] == {"age":56}
    assert [x.args[0] for x in llm.call_args_list] == ["suggest"]


def test_low_confidence_review_clips_evidence_and_replays_without_llm(runtime):
    p, task, _, state, llm = enable(runtime)
    llm.side_effect = [proposal(confidence=.4), proposal()]
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text":"other" * 300 + "\nAge: 56"}):
        p.run(task)
    assert state["values"] == {"age":56}
    phase, inputs = llm.call_args.args
    assert phase == "dispute" and list(inputs["fields"]) == ["age"]
    assert len(inputs["ocr"]["pages"][0]["text"]) < 200
    assert events(p, "smart_review.result")[0]["changes"] == {"age":"confirmed"}
    assert events(p, "ai.dispute.completed")[0]["effort"] == "high"
    p.run(task, "saved")
    assert llm.call_count == 2
    assert main.fetch_task(task)["assessments"][0]["candidate"]["smart_review"]["initial_confidence"] == .4


@pytest.mark.parametrize("answer", [
    proposal(age=57), proposal(source_page=2), proposal(source_text="invented"), proposal(field_id="flags"),
    proposal(action="review"), proposal(issue_codes=["field_uncertain"]), proposal(occurrence_id="other"),
    LLMError("ai_request_timeout","timeout"), LLMError("ai_output_invalid", "bad"),
])
def test_inconclusive_review_cannot_release_a_hold(runtime, answer):
    p, task, b, state, llm = enable(runtime)
    llm.side_effect = [proposal(confidence=.4), answer]
    p.run(task)
    b.save.assert_not_called()
    assert p.task(task)["status"] == "needs_review"
    assert events(p, "smart_review.result")[0]["changes"] == {"age":"pending"}


def test_budget_and_round_limit(runtime):
    p, task, b, state, llm = enable(runtime, llm_review_budget_min=0)
    llm.return_value = proposal(confidence=.4)
    p.run(task)
    assert llm.call_count == 1
    assert events(p, "smart_review.result")[0]["status"] == "budget_exhausted"
    p.s.apply({"llm_review_budget_min":1, "llm_dispute_rounds":2})
    llm.side_effect = [proposal(),proposal(age=58)]
    p.run(task, "matching")
    assert [x.args[0] for x in llm.call_args_list] == ["suggest","dispute","dispute"]
    b.save.assert_not_called()


def test_missing_scalar_only_when_exact_value_matches(runtime):
    p, task, _, state, llm = enable(runtime)
    llm.side_effect = [proposal(), proposal(field_id="sex", source_text="Sex: Female",
                                           raw_value="Female", proposed_value="F")]
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text":"Age: 56\nSex: Female"}):
        p.run(task)
    assert state["values"] == {"age":56,"sex":"F"}
    assert list(llm.call_args.args[1]["fields"]) == ["sex"]
    assert events(p, "smart_review.result")[0]["changes"] == {"sex":"recovered"}


def test_ambiguous_omission_stays_pending(runtime):
    p, task, _, state, llm = enable(runtime)
    llm.side_effect = [proposal(), proposal(field_id="sex", source_text="Sex: Female",
                                           raw_value="Female", proposed_value="M")]
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text":"Age: 56\nSex: Female"}):
        p.run(task)
    assert state["values"] == {"age":56}
    assert events(p, "smart_review.result")[0]["changes"] == {"sex":"pending"}


def test_duplicate_ocr_rows_hold_even_on_timeout(runtime):
    p, task, b, _, llm = enable(runtime)
    llm.side_effect = [proposal(), LLMError("ai_request_timeout","timeout")]
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text":"Age: 56\nAge: 60"}):
        p.run(task)
    b.save.assert_not_called()
    assert "multiple_objects" in main.fetch_task(task)["assessments"][0]["reasons"]


def test_cross_report_review_keeps_conflict(runtime):
    p, task, _, _, llm = enable(runtime)
    groups = [dict(id=str(i), pages=[i], title=str(i), uncertain=False) for i in (1,2)]
    pages = [{"page":1,"text":"Age: 56"}, {"page":2,"text":"Age: 60"}]
    llm.side_effect = [proposal(), proposal(age=60, source_page=2, source_text="Age: 60"), proposal()]
    final, issues = p.evaluate_reports(task, LLMClient(p.s), snapshot(), {"values":{}}, pages, groups)
    assert not final and any(x["code"] == "cross_report_conflict" for x in issues)
    assert [x["page"] for x in llm.call_args.args[1]["ocr"]["pages"]] == [1,2]
    assert events(p,"smart_review.result")[0]["changes"] == {"age":"pending"}


def test_empty_prose_recall_is_review_only(runtime):
    p, task, b, _, llm = enable(runtime)
    empty = {"candidates":[], "issues":[]}
    llm.side_effect = [empty, empty, proposal(source_text="Age was 56")]
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text":"Age was 56"}):
        p.run(task)
    assert llm.call_args.args[0] == "dispute"
    assert events(p, "smart_review.result")[0]["changes"] == {"age":"pending"}
    b.save.assert_not_called()
    p.run(task, "saved")
    assert llm.call_count == 3
    assert any(x["issue_code"] == "smart_review_pending" and x["status"] == "open"
               for x in main.fetch_task(task)["issues"])


def test_ambiguous_route_can_recall_only_missing_field(runtime):
    from test_ai_pipeline import two_form_snapshot
    p, task, *_ = enable(runtime)
    group = dict(id="pages-1",title="report",pages=[1],uncertain=False)
    pages = [{"page":1,"text":"姓名 张三\n检查结果为阳性"}]
    def response(phase, inputs):
        if phase == "route_forms":
            return {"routes":[{"report_id":group["id"],"uncertain":True,"form_codes":[]}]}
        if phase == "suggest":
            return proposal(field_id="name",form_code="patientForm",source_text="姓名 张三",proposed_value="张三")
        assert phase == "dispute"
        assert inputs["review_reasons"] == {"result":["route_uncertain"]}
        return {"candidates":[], "issues":[]}
    with patch("app.pipeline.LLMClient.propose",side_effect=response):
        p.evaluate_reports(task, LLMClient(p.s), two_form_snapshot(), {"values":{}},pages,[group])
    assert events(p,"smart_review.result")[0]["changes"] == {"result":"pending"}


def test_remaining_budget_expires_before_second_round(runtime):
    p, task, b, _, llm = enable(runtime, llm_dispute_rounds=2, llm_review_budget_min=1)
    llm.side_effect = [proposal(confidence=.2), proposal()]
    with patch("app.smart_review.time") as clock:
        clock.monotonic.side_effect = [0, 0, 61, 61]
        p.run(task)
    assert llm.call_count == 2
    b.save.assert_not_called()
    assert events(p, "smart_review.result")[0]["status"] == "budget_exhausted"


def test_non_review_modes_do_not_schedule_extra_calls(runtime):
    p, task, b, _, llm = runtime
    llm.return_value = proposal(confidence=.4)
    for mode in ("off", "deep"):
        p.s.apply({"llm_thinking_mode": mode})
        p.run(task)
    assert [x.args[0] for x in llm.call_args_list] == ["suggest","suggest"]
    b.save.assert_not_called()


@pytest.mark.parametrize("coverage", [False, True])
def test_agreement_cannot_override_a_literal_value(runtime, coverage):
    p, task, b, _, llm = enable(runtime, llm_review_coverage=coverage)
    llm.side_effect = [proposal(age=99,confidence=.4), proposal(age=99)]
    p.run(task)
    b.save.assert_not_called()
    assert events(p,"smart_review.result")[0]["changes"] == {"age":"pending"}


@pytest.mark.parametrize("initial", [(12, 8, 8), (12, 8)])
@pytest.mark.parametrize("response", ["valid", "other_row", "wrong", "timeout"])
def test_table_review_targets_only_one_cell(runtime, initial, response):
    from test_row_mapping import make_template, suggestions
    p, task, business, state, llm = enable(runtime)
    business.crf_snapshot.return_value = make_template(("长度", "宽度", "厚度"), "abc")
    first = {"candidates": suggestions("12 8 3", initial, "abc"), "issues": []}
    line = "21 8 3" if response == "other_row" else "12 8 3"
    second = {"candidates": suggestions(line, [8 if response == "wrong" else 3], "c"), "issues": []}
    llm.side_effect = [first, LLMError("ai_request_timeout", "timeout") if response == "timeout" else second]
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "长度 宽度 厚度\n12 8 3\n21 8 3"}):
        p.run(task)
    phase, inputs = llm.call_args.args
    assert phase == "dispute" and list(inputs["fields"]) == ["c"]
    assert inputs["target_row"]["text"] == "12 8 3"
    assert inputs["ocr"]["pages"][0]["text"] == "长度 宽度 厚度"
    expected = {"a": 12, "b": 8}
    if response == "valid":
        expected["c"] = 3
    assert state["values"] == {"f": [expected]}
    p.run(task, "saved")
    assert business.save.call_count == 1 and llm.call_count == 2


def test_bad_review_evidence_is_local_to_the_field(runtime):
    from test_row_mapping import make_template, suggestions
    p, task, business, state, llm = enable(runtime)
    business.crf_snapshot.return_value = make_template(("长度", "宽度", "厚度"), "abc")
    first = {"candidates": suggestions("12 8 3", (12, 3, 8), "abc"), "issues": []}
    second = {"candidates": suggestions("12 8 3", (8,), "b") + suggestions("bad", (3,), "c"), "issues": []}
    llm.side_effect = [first, second]
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "长度 宽度 厚度\n12 8 3"}):
        p.run(task)
    assert state["values"] == {"f": [{"a": 12, "b": 8}]}
    assert events(p, "smart_review.result")[0]["changes"] == {"b": "corrected", "c": "pending"}


def test_single_numbered_clue_survives_partial_extraction(runtime):
    p, task, business, state, llm = enable(runtime)
    snap = snapshot(repeat=True)
    business.crf_snapshot.return_value = snap
    llm.side_effect = [proposal(), LLMError("ai_request_timeout", "timeout")]
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "Age: 56\n7\nSex\nFemale\nMale"}):
        p.run(task)
    phase, inputs = llm.call_args.args
    assert phase == "dispute" and list(inputs["fields"]) == ["sex"]
    assert inputs["review_reasons"] == {"sex": ["column_uncertain"]}
    assert state["values"] == {"form": [{"age": 56}]}
    p.run(task, "saved")
    assert llm.call_count == 2 and business.save.call_count == 1
