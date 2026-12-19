import json
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app import main
from app.ai import Candidate, LLMClient, LLMError, Proposal, suggestion_system_prompt
from app.config import Settings
from app.crf import is_null_value
from app.decisions import decide
from app.db import now
from test_ai_pipeline import runtime, snapshot, proposal


_CLIENT_PROPOSE = LLMClient.propose


@pytest.mark.parametrize("value", [None, "null", " NULL ", {"value": None}, {"value": {"value": "null"}}])
def test_null_candidate_is_skipped_without_claiming_it_was_entered(value):
    final, issues = decide(snapshot(), {"values": {"age": 40}}, proposal(age=value, action="review"))
    assert final == []
    assert any(x.get("write_skipped") for x in issues)
    assert not any("adopted_value" in x or "已尽可能录入" in x.get("message", "") for x in issues)


def test_invalid_enum_does_not_claim_null_was_entered():
    final, issues = decide(snapshot(), {"values": {}}, proposal(field_id="sex", age="invalid", action="review"))
    assert final == []
    assert any(x["code"] == "enum_unmapped" for x in issues)
    assert not any("adopted_value" in x for x in issues)


def test_only_null_candidates_never_call_save(runtime):
    p, task, business, state, llm = runtime
    state["values"] = {"age": 40}
    llm.return_value = proposal(age=None, action="review", source_text="unmatched evidence")
    p.run(task)
    business.save.assert_not_called()
    assert state["values"] == {"age": 40}
    result = main.fetch_task(task)
    assert result["imported_field_count"] == 0
    assert result["write_batches"] == []
    assert not any("已采用合法建议值" in x["payload"].get("message", "") for x in result["issues"])


@pytest.mark.parametrize("repeat", [False, True])
def test_null_field_preserves_existing_value_and_valid_sibling_is_written(runtime, repeat):
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = snapshot(repeat=repeat)
    state["values"] = {"form": [{"sex": "F"}]} if repeat else {"sex": "F"}
    llm.return_value = {"primary_form_code": "form", "issues": [], "candidates": [
        proposal()["candidates"][0],
        proposal(field_id="sex", age=None, action="review")["candidates"][0],
    ]}
    p.run(task)
    assert state["values"] == ({"form": [{"sex": "F"}, {"age": 56}]} if repeat else {"sex": "F", "age": 56})
    assert main.fetch_task(task)["imported_field_count"] == 1
    business.save.assert_called_once()
    with p.repo.connection() as c:
        assert c.execute("SELECT field_id FROM field_candidates WHERE task_id=?", (task,)).fetchall()[0][0] == "age"


@pytest.mark.parametrize("value", [None, "null", {"value": None}])
def test_retry_write_skips_stored_null_and_saves_valid_field(runtime, value):
    p, task, business, state, _ = runtime
    p.update(task, "needs_review", "validating", case_id="case")
    p.store_snapshot(task, snapshot())
    state["values"] = {"sex": "F"}
    with p.repo.connection() as c:
        c.execute("INSERT INTO ocr_results(task_id,pages_json,created_at) VALUES(?,?,?)", (task, json.dumps([{"page": 1, "text": "Age: 0"}]), now()))
        for code, final_value in [("sex", value), ("age", 0)]:
            item = {**proposal(0, source_text="Age: 0")["candidates"][0], "field_id": code, "final_value": final_value}
            c.execute("INSERT INTO field_candidates(task_id,field_id,proposal_json,final_value_json,decision) VALUES(?,?,?,?,'validated')",
                      (task, code, json.dumps(item), json.dumps(final_value)))
    p.run(task, mode="write")
    business.save.assert_called_once()
    assert business.save.call_args.args[1] == {"age": 0}
    assert state["values"] == {"sex": "F", "age": 0}
    assert main.fetch_task(task)["imported_field_count"] == 1


def test_null_candidate_does_not_replace_legal_candidate_for_same_field():
    first = proposal()
    first["candidates"].append(proposal(age=None, confidence=1)["candidates"][0])
    final, _ = decide(snapshot(), {"values": {}}, first)
    assert [x["final_value"] for x in final] == [56]


@pytest.mark.parametrize("value", [0, False, "0", "无", {"value": 0}, {"value": False}])
def test_zero_false_and_negative_answer_are_not_null(value):
    assert not is_null_value(value)


@pytest.mark.parametrize("phase", ["suggest", "dispute"])
@pytest.mark.parametrize("value", [None, "null", " NULL ", {"value": None}, {"value": {"value": "null"}}])
def test_model_null_suggestions_are_omitted_before_returning_proposal(phase, value):
    client = LLMClient(Settings())
    output = proposal()
    output["candidates"].append(proposal(field_id="sex", age=value)["candidates"][0])
    with patch.object(client, "complete_json", return_value=output):
        result = client.propose(phase, {})
    assert [x["field_id"] for x in result["candidates"]] == ["age"]
    with pytest.raises(ValidationError):
        Candidate.model_validate(proposal(age=value)["candidates"][0])


def test_all_null_model_suggestions_become_empty_candidates():
    assert Proposal.model_validate(proposal(age=None)).candidates == []


def test_missing_suggestion_value_still_fails_contract():
    client = LLMClient(Settings())
    output = proposal()
    del output["candidates"][0]["proposed_value"]
    with patch.object(client, "complete_json", return_value=output):
        with pytest.raises(LLMError, match="结构合同"):
            client.propose("suggest", {})


@pytest.mark.parametrize("value", [0, False, "0", "无", {"value": 0}, {"value": False}])
def test_actual_values_survive_suggestion_filter(value):
    result = Proposal.model_validate(proposal(age=value))
    assert len(result.candidates) == 1
    assert result.candidates[0].proposed_value == value


@pytest.mark.parametrize("inputs", [{}, {"retry_instruction": "invalid_output"}, {"retry_instruction": "invalid_candidates"}, {"retry_instruction": True}])
def test_all_suggestion_prompts_prohibit_null_values(inputs):
    prompt = suggestion_system_prompt("suggest", inputs)
    assert "省略整个候选" in prompt
    assert '禁止为 null、字符串 "null" 或 {"value": null}' in prompt
    assert "review 也不得包含 null 建议" in prompt


@pytest.mark.parametrize("only_null", [False, True])
def test_cached_suggestions_contain_only_actual_values(runtime, only_null):
    p, task, *_ = runtime
    client = LLMClient(p.s)
    output = proposal(age=None)
    if not only_null:
        output["candidates"].append(proposal()["candidates"][0])
    inputs = {"report": {"pages": [1]}}
    # Exercise real response parsing; runtime replaces propose for other tests.
    with patch.object(client, "propose", _CLIENT_PROPOSE.__get__(client)), patch.object(client, "complete_json", return_value=output) as complete:
        first = p.ai_run(task, client, "suggest", 0, inputs)
        cached = p.ai_run(task, client, "suggest", 0, inputs)
    complete.assert_called_once()
    assert first == cached
    assert [x["proposed_value"] for x in first["candidates"]] == ([] if only_null else [56])
    with p.repo.connection() as c:
        stored = json.loads(c.execute("SELECT output_json FROM ai_runs WHERE task_id=?", (task,)).fetchone()[0])
    assert stored == first


def test_old_null_suggestion_cache_is_not_reused(runtime):
    p, task, *_ = runtime
    client = LLMClient(p.s)
    with p.repo.connection() as c:
        c.execute("INSERT INTO ai_runs(task_id,phase,round_no,provider,model,prompt_version,input_json,output_json,status,created_at) VALUES(?,'suggest',0,?,?,'crf-form-routing-v7','{}',?,'completed',?)",
                  (task, client.s.llm_provider, client.s.llm_model, json.dumps(proposal(age=None)), now()))
    with patch.object(client, "propose", _CLIENT_PROPOSE.__get__(client)), patch.object(client, "complete_json", return_value=proposal()) as complete:
        result = p.ai_run(task, client, "suggest", 0, {})
    complete.assert_called_once()
    assert [x["proposed_value"] for x in result["candidates"]] == [56]
