import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from app.adapters import AdapterError
from app import main
from app.crf import build_snapshot
from app.write_plan import plan_write_batches
from app.db import now
from test_ai_pipeline import runtime, snapshot, proposal


@pytest.mark.parametrize("repeat", [False, True])
def test_six_invalid_fields_do_not_block_valid_field_in_same_report(runtime, repeat):
    p, task, business, state, llm = runtime
    invalid = {
        "familyDiseaseHistoryMark": ("enum", "radio", "invalid"),
        "drinkingMark": ("enum", "radio", "invalid"),
        "smokingMark": ("enum", "radio", "invalid"),
        "tumorDate": ("date", "date", "2026"),
        "surStartTime": ("date-time", "date-time", "unknown"),
        "surEndTime": ("date-time", "date-time", "unknown"),
    }
    children = [{"code": "age", "name": "Age", "data_type": "number", "show_type": "number"}]
    children += [{"code": code, "name": code, "data_type": kind, "show_type": show}
                 for code, (kind, show, _) in invalid.items()]
    properties = {child["code"]: {"type": "number" if child["code"] == "age" else "string"} for child in children}
    if repeat:
        properties = {"form": {"type": "array", "items": {"properties": properties}}}
    business.crf_snapshot.return_value = build_snapshot(
        {"code": "dr", "version_number": "1", "form_id": "form"},
        {"properties": properties},
        {"properties": [{"code": "form", "name": "Report", "data_type": "array" if repeat else "",
                         "show_type": "row" if repeat else "group", "properties": children}]},
        [{"dict_code": code, "items": [{"key": "Y", "value": "Yes"}, {"key": "N", "value": "No"}]}
         for code, (kind, _, _) in invalid.items() if kind == "enum"],
    )
    llm.return_value = {"primary_form_code": "form", "issues": [], "candidates": [
        proposal()["candidates"][0],
        *[{**proposal()["candidates"][0], "field_id": code, "proposed_value": value}
          for code, (_, _, value) in invalid.items()],
    ]}

    p.run(task)

    assert state["values"] == ({"form": [{"age": 56}]} if repeat else {"age": 56})
    business.save.assert_called_once()
    result = main.fetch_task(task)
    assert result["status"] == "succeeded_with_issues"
    assert result["verify_status"] == "verified"
    assert result["imported_field_count"] == 1
    assert {issue["field_id"] for issue in result["issues"] if issue["payload"].get("write_blocked")} == set(invalid)
    assert len(result["write_batches"]) == 1
    assert result["write_batches"][0]["status"] == "verified"


@pytest.mark.parametrize("include_valid", [True, False])
@pytest.mark.parametrize("invalid_kind", ["value", "missing_field", "dependency", "group"])
def test_write_retry_skips_invalid_first_batch_and_writes_later_valid_batch(runtime, invalid_kind, include_valid):
    p, task, business, state, _ = runtime
    snap = snapshot()
    first_code, first_value = "sex", "invalid"
    if invalid_kind == "missing_field":
        first_code = "removed_field"
    elif invalid_kind == "dependency":
        first_value = "M"
        snap["template"]["properties"][0]["properties"][1]["depend_on"] = {"field_code": "flags", "value": "A"}
    elif invalid_kind == "group":
        first_value = "M"
        state["values"]["first"] = "invalid rows"
    business.crf_snapshot.return_value = snap
    candidates = [
        {**proposal()["candidates"][0], "field_id": first_code, "final_value": first_value, "source_page": 1, "form_code": "first"},
        {**proposal()["candidates"][0], "final_value": 56, "source_page": 2},
    ]
    # Keep the earlier invalid candidate in a distinct real form/batch.
    template = snap["template"]["properties"]
    sex = template[0]["properties"].pop(1)
    template.insert(0, {"code": "first", "name": "First", "show_type": "group", "properties": [sex]})
    if invalid_kind == "group":
        template[0].update(data_type="array", show_type="row")
        snap["schema"]["properties"]["first"] = {"type": "array", "items": {"properties": {"sex": {"type": "string"}}}}
    if not include_valid:
        candidates[1]["final_value"] = "invalid"
    p.update(task, "needs_review", "validating", case_id="case")
    p.store_snapshot(task, snap)
    with p.repo.connection() as c:
        pages = [{"page": n, "text": "Age: 56"} for n in (1, 2)]
        c.execute("INSERT INTO ocr_results(task_id,pages_json,created_at) VALUES(?,?,?)", (task, json.dumps(pages), now()))
        for item in candidates:
            c.execute("INSERT INTO field_candidates(task_id,field_id,proposal_json,final_value_json,decision) VALUES(?,?,?,?,'validated')",
                      (task, item["field_id"], json.dumps(item), json.dumps(item["final_value"])))

    p.run(task, mode="write")

    expected = {"first": "invalid rows"} if invalid_kind == "group" else {}
    if include_valid:
        expected["age"] = 56
        business.save.assert_called_once()
        assert p.task(task)["status"] == "succeeded_with_issues"
        assert p.task(task)["imported_field_count"] == 1
    else:
        business.save.assert_not_called()
        assert p.task(task)["status"] == "needs_review"
        assert p.task(task)["error_code"] == "write_validation_blocked"
        assert p.task(task)["imported_field_count"] == 0
        assert p.task(task)["write_status"] != "partial"
        assert p.task(task)["verify_status"] != "partial"
        assert main.fetch_task(task)["write_batches"] == []
    assert state["values"] == expected


def test_write_retry_skips_invalid_field_and_writes_valid_sibling_in_same_batch(runtime):
    p, task, business, state, _ = runtime
    snap = snapshot()
    business.crf_snapshot.return_value = snap
    p.update(task, "needs_review", "validating", case_id="case")
    p.store_snapshot(task, snap)
    candidates = [
        {**proposal()["candidates"][0], "field_id": "sex", "final_value": "invalid"},
        {**proposal()["candidates"][0], "final_value": 56},
    ]
    with p.repo.connection() as c:
        pages = [{"page": n, "text": "Age: 56"} for n in (1, 2)]
        c.execute("INSERT INTO ocr_results(task_id,pages_json,created_at) VALUES(?,?,?)", (task, json.dumps(pages), now()))
        for item in candidates:
            c.execute("INSERT INTO field_candidates(task_id,field_id,proposal_json,final_value_json,decision) VALUES(?,?,?,?,'validated')",
                      (task, item["field_id"], json.dumps(item), json.dumps(item["final_value"])))

    p.run(task, mode="write")

    business.save.assert_called_once()
    assert business.save.call_args.args[1] == {"age": 56}
    assert state["values"] == {"age": 56}
    result = main.fetch_task(task)
    assert result["status"] == "succeeded_with_issues"
    assert result["verify_status"] == "verified"
    assert result["imported_field_count"] == 1
    assert any(issue["field_id"] == "sex" and issue["issue_code"] == "enum_unmapped"
               and issue["payload"].get("write_blocked") for issue in result["issues"])


def test_write_retry_revalidates_skipped_candidates_and_writes_valid_sibling(runtime):
    p, task, business, state, _ = runtime
    snap = snapshot()
    business.crf_snapshot.return_value = snap
    p.update(task, "needs_review", "validating", case_id="case")
    p.store_snapshot(task, snap)
    candidates = [
        {**proposal()["candidates"][0], "field_id": "sex", "final_value": "invalid"},
        {**proposal()["candidates"][0], "final_value": 56},
    ]
    with p.repo.connection() as c:
        pages = [{"page": n, "text": "Age: 56"} for n in (1, 2)]
        c.execute("INSERT INTO ocr_results(task_id,pages_json,created_at) VALUES(?,?,?)", (task, json.dumps(pages), now()))
        for item in candidates:
            c.execute("INSERT INTO field_candidates(task_id,field_id,proposal_json,final_value_json,decision) VALUES(?,?,?,?,'skipped')",
                      (task, item["field_id"], json.dumps(item), json.dumps(item["final_value"])))

    p.run(task, mode="write")

    business.save.assert_called_once()
    assert business.save.call_args.args[1] == {"age": 56}
    assert state["values"] == {"age": 56}
    result = main.fetch_task(task)
    assert result["status"] == "succeeded_with_issues"
    assert result["verify_status"] == "verified"
    assert result["imported_field_count"] == 1
    assert any(issue["field_id"] == "sex" and issue["issue_code"] == "enum_unmapped"
               and issue["payload"].get("write_blocked") for issue in result["issues"])
    with p.repo.connection() as c:
        assert c.execute("SELECT decision FROM field_candidates WHERE task_id=? AND field_id='sex'", (task,)).fetchone()[0] == "blocked"


@contextmanager
def three_reports(pipeline, business):
    business.crf_snapshot.return_value = snapshot(repeat=True)
    source = Path(pipeline.task(1)["path"])

    @contextmanager
    def render(path):
        yield [(source, number) for number in (1, 2, 3)]

    pipeline.render = render

    def propose(phase, inputs):
        if phase == "group_reports":
            return {"reports": [{"title": f"report {number}", "pages": [number], "uncertain": False} for number in (1, 2, 3)]}
        return proposal(source_page=inputs["report"]["pages"][0])

    with patch("app.pipeline.LLMClient.propose", side_effect=propose):
        yield


def test_report_writes_are_serial_and_each_uses_fresh_case_values(runtime):
    p, task, business, state, _ = runtime
    save = business.save.side_effect
    operations = []

    def read(*args, **kwargs):
        operations.append("read")
        return copy.deepcopy(state)

    def write(*args, **kwargs):
        operations.append("write")
        result = save(*args, **kwargs)
        state["version"] = str(int(state["version"]) + 1)
        return result

    business.current_case.side_effect = read
    business.save.side_effect = write
    with three_reports(p, business):
        p.run(task)

    assert p.task(task)["status"] == "succeeded"
    assert [len(call.args[1]["form"]) for call in business.save.call_args_list] == [1, 2, 3]
    assert [call.args[2] for call in business.save.call_args_list] == ["1", "2", "3"]
    assert len({call.args[3] for call in business.save.call_args_list}) == 3
    for index, operation in enumerate(operations):
        if operation == "write":
            assert operations[index + 1] == "read"
    assert p.task(task)["imported_field_count"] == 3
    with p.repo.connection() as c:
        batches = c.execute("SELECT status,candidates_json FROM write_batches ORDER BY id").fetchall()
    assert [row["status"] for row in batches] == ["verified"] * 3
    assert [len(json.loads(row["candidates_json"])) for row in batches] == [1, 1, 1]


@pytest.mark.parametrize("persist_before_failure", [False, True])
def test_retry_rechecks_ambiguous_batch_and_resumes_without_duplicate_rows(runtime, persist_before_failure):
    p, task, business, state, _ = runtime
    save = business.save.side_effect
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            if persist_before_failure:
                save(*args, **kwargs)
            raise AdapterError("api_failed", "simulated lost response")
        return save(*args, **kwargs)

    business.save.side_effect = fail_second
    with three_reports(p, business):
        p.run(task)
    failed = p.task(task)
    assert failed["status"] == "api_failed"
    assert failed["write_status"] == "partial"
    assert failed["verify_status"] == "partial"
    assert failed["imported_field_count"] == 1
    assert calls == 2
    assert len(state["values"]["form"]) == (2 if persist_before_failure else 1)

    business.save.reset_mock()
    business.save.side_effect = save
    p.run(task, mode="write")

    assert p.task(task)["status"] == "succeeded_with_issues"
    assert p.task(task)["imported_field_count"] == 3
    assert business.save.call_count == (1 if persist_before_failure else 2)
    assert len(state["values"]["form"]) == 3
    with p.repo.connection() as c:
        assert {row[0] for row in c.execute("SELECT decision FROM field_candidates WHERE task_id=?", (task,))} == {"verified"}
        assert not c.execute("SELECT id FROM write_batches WHERE status NOT IN ('verified','superseded')").fetchall()


def test_readback_failure_stops_before_next_batch_and_preserves_verified_count(runtime):
    p, task, business, state, _ = runtime
    save = business.save.side_effect
    calls = 0

    def drop_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        return save(*args, **kwargs) if calls == 1 else {"code": 200}

    business.save.side_effect = drop_second
    with three_reports(p, business):
        p.run(task)

    assert calls == 2
    assert p.task(task)["status"] == "api_failed"
    assert p.task(task)["verify_status"] == "failed"
    assert p.task(task)["imported_field_count"] == 1
    with p.repo.connection() as c:
        assert [row[0] for row in c.execute("SELECT status FROM write_batches ORDER BY id")] == ["verified", "unverified"]

    business.save.reset_mock()
    business.save.side_effect = save
    p.run(task, mode="write")
    assert business.save.call_count == 2
    assert len(state["values"]["form"]) == 3
    assert p.task(task)["imported_field_count"] == 3
    assert p.task(task)["verify_status"] == "verified"


def test_recheck_does_not_finish_task_with_unsubmitted_candidates(runtime):
    p, task, business, state, _ = runtime
    save = business.save.side_effect
    calls = 0

    def lose_second_response(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = save(*args, **kwargs)
        if calls == 2:
            raise AdapterError("api_failed", "lost response")
        return result

    business.save.side_effect = lose_second_response
    with three_reports(p, business):
        p.run(task)
    p.recheck(task)

    assert p.task(task)["status"] == "needs_review"
    assert p.task(task)["write_status"] == "partial"
    assert p.task(task)["imported_field_count"] == 2
    assert len(state["values"]["form"]) == 2
    assert calls == 2


def test_plan_keeps_dependencies_together_when_splitting_scalar_fields():
    fields = {f"field{number}": {"form_code": "form", "data_type": "number"} for number in range(101)}
    fields["field60"]["depend_on"] = {"field_code": "field0", "value": 1}
    candidates = [{"field_id": code, "form_code": "form", "final_value": 1} for code in fields]
    batches = plan_write_batches(fields, candidates)

    assert len(batches) == 3
    assert max(map(len, batches)) <= 50
    containing_zero = next(batch for batch in batches if any(item["field_id"] == "field0" for item in batch))
    assert "field60" in {item["field_id"] for item in containing_zero}


def test_large_repeat_occurrence_is_never_split_mid_row():
    fields = {f"field{number}": {"form_code": "form", "repeat_group": "row"} for number in range(75)}
    candidates = [{"field_id": code, "final_value": "value", "report_id": report} for report in ("report1", "report2") for code in fields]

    batches = plan_write_batches(fields, candidates)

    assert len(batches) == 2
    assert [len(batch) for batch in batches] == [75, 75]
    assert [{item["report_id"] for item in batch} for batch in batches] == [{"report1"}, {"report2"}]


def test_lost_manual_update_response_preserves_new_proposal_for_retry(runtime):
    p, task, business, state, _ = runtime
    p.run(task)
    save = business.save.side_effect

    def lose_response(*args, **kwargs):
        save(*args, **kwargs)
        raise AdapterError("api_failed", "lost response")

    business.save.side_effect = lose_response
    with pytest.raises(AdapterError):
        p.save_verified(task, {"code": "dr"}, snapshot(), state, [
            {"field_id": "age", "form_code": "form", "final_value": 57}
        ], operator="manual")
    with p.repo.connection() as c:
        candidate = c.execute("SELECT final_value_json,decision FROM field_candidates WHERE task_id=?", (task,)).fetchone()
    assert json.loads(candidate["final_value_json"]) == 57
    assert candidate["decision"] == "validated"

    business.save.reset_mock()
    business.save.side_effect = save
    p.retry_write(task, p.task(task))
    business.save.assert_not_called()
    assert state["values"]["age"] == 57
    assert p.task(task)["verify_status"] == "verified"


def test_recheck_cannot_verify_an_unexpected_case_status_change(runtime):
    p, task, business, state, _ = runtime
    save = business.save.side_effect

    def change_status(*args, **kwargs):
        result = save(*args, **kwargs)
        state["case_status"] = "1"
        return result

    business.save.side_effect = change_status
    p.run(task)
    assert p.task(task)["verify_status"] == "failed"
    with pytest.raises(AdapterError, match="case_status"):
        p.recheck(task)


def test_retry_does_not_overwrite_later_changes_to_verified_fields(runtime):
    p, task, business, state, _ = runtime
    p.run(task)
    state["values"]["age"] = 60
    business.save.reset_mock()

    p.run(task, mode="write")

    business.save.assert_not_called()
    assert state["values"]["age"] == 60
    assert p.task(task)["status"] == "needs_review"
    assert p.task(task)["error_code"] == "conflict"


def test_verified_manual_correction_supersedes_only_its_failed_batch(runtime):
    p, task, business, state, _ = runtime
    p.run(task)
    save = business.save.side_effect
    business.save.side_effect = AdapterError("api_failed", "request rejected")
    with pytest.raises(AdapterError):
        p.save_verified(task, {"code": "dr"}, snapshot(), state, [
            {"field_id": "age", "form_code": "form", "final_value": 57}
        ], operator="manual")
    business.save.side_effect = save
    p.save_verified(task, {"code": "dr"}, snapshot(), state, [
        {"field_id": "age", "form_code": "form", "final_value": 58}
    ], operator="manual")
    assert state["values"]["age"] == 58
    with p.repo.connection() as c:
        statuses = [row[0] for row in c.execute("SELECT status FROM write_batches ORDER BY id")]
    assert statuses == ["verified", "superseded", "verified"]


def test_two_files_for_same_case_cannot_overwrite_each_others_appended_rows(runtime):
    p, task, business, state, _ = runtime
    snap = snapshot(repeat=True)
    business.crf_snapshot.return_value = snap
    with p.repo.connection() as c:
        c.execute("UPDATE tasks SET case_id='case',disease_id='dr' WHERE id=?", (task,))
        file_id = c.execute("SELECT file_id FROM tasks WHERE id=?", (task,)).fetchone()[0]
        c.execute("INSERT INTO files(path,disease_dir,patient_no,name,size,mtime_ns,first_seen_at,last_seen_at) SELECT path||'.second',disease_dir,patient_no,'second.jpg',size,mtime_ns,first_seen_at,last_seen_at FROM files WHERE id=?", (file_id,))
        second_file = c.execute("SELECT max(id) FROM files").fetchone()[0]
        second_task = c.execute("INSERT INTO tasks(file_id,status,stage,idempotency_key,case_id,disease_id,created_at,updated_at) VALUES(?,'queued','queued','second-key','case','dr',?,?)", (second_file, now(), now())).lastrowid
    save = business.save.side_effect
    first_in_save, release_first, second_started, second_read = (threading.Event() for _ in range(4))
    local = threading.local()

    def read(*args, **kwargs):
        if getattr(local, "second", False):
            second_read.set()
        return copy.deepcopy(state)

    def write(*args, **kwargs):
        if not getattr(local, "second", False):
            first_in_save.set()
            assert release_first.wait(5)
        return save(*args, **kwargs)

    def run_write(task_id, report_id, second=False):
        local.second = second
        if second:
            second_started.set()
        return p.save_verified(task_id, {"code": "dr"}, snap, {}, [
            {"field_id": "age", "form_code": "form", "final_value": 56, "report_id": report_id, "disposition": "auto"}
        ])

    business.current_case.side_effect = read
    business.save.side_effect = write
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run_write, task, "report1")
        assert first_in_save.wait(5)
        second = pool.submit(run_write, second_task, "report2", True)
        try:
            assert second_started.wait(5)
            assert not second_read.wait(0.2)
        finally:
            release_first.set()
        first.result(timeout=5)
        second.result(timeout=5)
    assert len(state["values"]["form"]) == 2
    assert [len(call.args[1]["form"]) for call in business.save.call_args_list] == [1, 2]


@pytest.mark.parametrize("upgrade", [False, True])
def test_c06_lost_response_protects_manual_changes_and_version(runtime, upgrade):
    p, task, business, state, _ = runtime
    business.crf_snapshot.return_value = snapshot(True)
    save = business.save.side_effect
    def lost(*args, **kwargs):
        save(*args, **kwargs)
        raise AdapterError("api_failed", "lost")
    business.save.side_effect = lost
    p.run(task)
    business.save.side_effect = save
    business.current_case.reset_mock()
    if upgrade:
        business.crf_snapshot.return_value["version_number"] = "2"
    else:
        state["values"]["form"][0]["age"] = 60
    p.run(task, mode="write")
    assert business.current_case.called
    business.save.assert_called_once()
    assert state["values"]["form"] == [{"age": 56 if upgrade else 60}]
    assert p.task(task)["error_code"] == ("schema_changed" if upgrade else "conflict")


def test_legacy_skipped_without_ocr_is_not_approved(runtime):
    p, task, business, state, _ = runtime
    p.update(task, "needs_review", "validating", case_id="case")
    p.store_snapshot(task, snapshot())
    with p.repo.connection() as c:
        c.execute("INSERT INTO field_candidates(task_id,field_id,proposal_json,final_value_json,decision) VALUES(?,'age',?,'56','skipped')",
                  (task, json.dumps(proposal()["candidates"][0])))
    p.run(task, mode="write")
    p.run(task, mode="write")
    business.save.assert_not_called()
    assert [x["issue_code"] for x in main.fetch_task(task)["issues"]] == ["evidence_uncertain"]


def test_prewrite_reread_detects_change(runtime):
    p, task, business, state, _ = runtime
    business.current_case.side_effect = [copy.deepcopy(state), {**state, "values": {"age": 42}}]
    p.run(task)
    business.save.assert_not_called()
    assert main.fetch_task(task)["issues"][0]["payload"]["candidate"]["current_value"] == 42


def test_lost_response_reviewer_can_retain_remote_edit(runtime):
    p, task, business, state, _ = runtime
    save = business.save.side_effect
    def lost(*args, **kwargs):
        save(*args, **kwargs)
        raise AdapterError("api_failed", "lost")
    business.save.side_effect = lost
    p.run(task)
    state["values"]["age"] = 60
    p.run(task, mode="write")
    issue = next(x for x in main.fetch_task(task)["issues"] if x["issue_code"] == "value_conflict")
    result = main.resolve_issue(task, issue["id"], main.ResolvePayload(
        action="leave_blank", operator_id="qa", instance_id="scalar",
        candidate_id=issue["payload"]["candidate_id"], source_page=1))
    assert result["write_batches"][0]["status"] == "superseded"
    assert result["imported_field_count"] == 0
    p.run(task, mode="matching")
    business.save.assert_called_once()
    assert state["values"] == {"age": 60}
