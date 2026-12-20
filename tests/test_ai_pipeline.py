import copy
import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from app import main
from app.adapters import AdapterError, BusinessAdapter, OCRAdapter
from app.ai import LLMClient, LLMError, Proposal, SYSTEM_PROMPT, suggestion_system_prompt
from app.config import Settings
from app.crf import build_snapshot, normalize_fields, field_index, validate_value, build_changes, same_value, canonical_json, digest
from app.token_budget import estimate_text_tokens
from app.db import Repository, now
from app.pipeline import Pipeline
from app.decisions import decide
from app.reports import reconcile_reports, report_groups
from app.reports import numbered_field_candidates


def test_numbered_lab_fallback_keeps_only_unique_valid_result_cells():
    fields = {
        code: {"field_id": code, "label": label, "form_code": "form",
               "repeat_group": "labs", "data_type": kind}
        for code, label, kind in [
            ("gravity", "比重(尿常规)", "number"),
            ("nitrite", "亚硝酸盐(尿常规)", "string"),
            ("rbc", "红细胞(尿常规)", "number"),
            ("rbc_other", "红细胞(其他)", "number"),
            ("ketone", "酮体定性(尿常规)", "number"),
        ]
    }
    text = "25\n比重\n1.019\n1.003-1.030\n历次结果\n9\n亚硝酸盐\n阴性\n阴性\n历次结果\n14\n红细胞\n1\n0-3\n历次结果\n8\n酮体定性\n阴性\n阴性\n历次结果\n"
    result = numbered_field_candidates(fields, [{"page": 1, "text": text}])
    assert {x["field_id"] for x in result} == {"gravity", "nitrite"}
    assert next(x for x in result if x["field_id"] == "gravity")["proposed_value"] == 1.019
    assert all(x["source_text"] in text for x in result)
    assert numbered_field_candidates(fields, [{"page": 1, "text": "25\n比重\n1.019\n历次结果\n"}]) == []


def test_empty_model_output_recovers_numbered_lab_values_without_dates(runtime):
    p, task, b, state, llm = runtime
    snap = snapshot(repeat=True)
    children = snap["template"]["properties"][0]["properties"]
    children.extend([
        {"code": "gravity", "name": "比重(尿常规)", "data_type": "number"},
        {"code": "nitrite", "name": "亚硝酸盐(尿常规)", "data_type": "string"},
    ])
    snap["schema"]["properties"]["form"]["items"]["properties"].update({
        "gravity": {"type": "number"}, "nitrite": {"type": "string"},
    })
    b.crf_snapshot.return_value = snap
    llm.return_value = {"candidates": [], "issues": []}
    text = "25\n比重\n1.019\n1.003-1.030\n历次结果\n9\n亚硝酸盐\n阴性\n阴性\n历次结果\n"
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": text, "pages": []}):
        p.run(task)
    b.save.assert_not_called()
    assert {x["candidate"]["field_id"] for x in main.fetch_task(task)["assessments"]} == {"gravity", "nitrite"}
    assert p.task(task)["status"] == "needs_review"


def snapshot(repeat=False, coll=False):
    children = [
        {"code": "age", "name": "Age", "data_type": "number", "show_type": "number", "item_belong": "中文分组", "input_constrains": "[0,130]"},
        {"code": "sex", "ref_id": "form.sex" if repeat else "sex", "name": "Sex", "data_type": "enum", "show_type": "radio"},
        {"code": "flags", "name": "Flags", "data_type": "enum", "show_type": "checkbox"},
    ]
    group = {"code": "form", "name": "Basic", "data_type": "array" if repeat else "", "show_type": "coll" if coll else "row" if repeat else "group", "properties": children}
    schema = {"properties": {x["code"]: {"type": "string" if x["data_type"] == "enum" else "number"} for x in children}}
    if repeat:
        schema = {"properties": {"form": {"type": "array", "items": schema}}}
    if coll:
        group["properties"].insert(0, {"code": "form_num", "ref_code": "form.form_seq", "items": [{"key": "seq1", "label": "First"}, {"key": "seq2", "label": "Second"}]})
    return build_snapshot({"code": "dr", "version_number": "1", "form_id": "form"}, schema, {"properties": [group]}, [{"dict_code": "sex", "items": [{"key": "M", "value": "Male"}, {"key": "F", "value": "Female"}]}, {"dict_code": "flags", "items": [{"key": "A", "value": "Alpha"}, {"key": "B", "value": "Beta"}]}])


def proposal(age=56, **extra):
    return {"primary_form_code": "form", "candidates": [{"form_code": "form", "field_id": "age", "raw_value": "56", "proposed_value": age, "source_page": 1, "source_text": "Age: 56", "confidence": .95, "action": "fill", "reason": "OCR evidence", "issue_codes": [], **extra}], "issues": []}


def many_field_snapshot(count=501):
    properties = {f"field{index}": {"type": "string"} for index in range(count)}
    children = [{"code": f"field{index}", "name": f"项目{index}", "data_type": "string", "show_type": "input"} for index in range(count)]
    properties["field0"] = {"type": "string"}
    children[0] = {"code": "field0", "name": "检查结果", "data_type": "enum", "show_type": "select", "ref_id": "field0"}
    return build_snapshot(
        {"code": "dr", "version_number": "1", "form_id": "bigForm"},
        {"properties": properties},
        {"properties": [{"code": "bigForm", "name": "超大表单", "data_type": "", "show_type": "group", "properties": children}]},
        [{"dict_code": "field0", "items": [{"key": "A", "value": "阳性"}, {"key": "B", "value": "阴性"}]}],
    )


def two_form_snapshot():
    return build_snapshot(
        {"code": "dr", "version_number": "1", "form_id": "multi"},
        {"properties": {"name": {"type": "string"}, "result": {"type": "string"}}},
        {"properties": [
            {"code": "patientForm", "name": "患者信息", "show_type": "group", "properties": [{"code": "name", "name": "姓名", "data_type": "string", "show_type": "input"}]},
            {"code": "labForm", "name": "检验信息", "show_type": "group", "properties": [{"code": "result", "name": "检查结果", "data_type": "string", "show_type": "input"}]},
        ]},
        [],
    )


@pytest.fixture
def runtime(tmp_path):
    repo = Repository(str(tmp_path / "test.sqlite3"))
    source = tmp_path / "dr" / "0001" / "image.jpg"
    source.parent.mkdir(parents=True); source.write_bytes(b"image")
    with repo.connection() as c:
        file_id = c.execute("INSERT INTO files(path,disease_dir,patient_no,name,size,mtime_ns,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?,?)", (str(source), "Disease", "0001", source.name, 5, 1, now(), now())).lastrowid
        task_id = c.execute("INSERT INTO tasks(file_id,status,stage,idempotency_key,created_at,updated_at) VALUES(?,'queued','queued','key',?,?)", (file_id, now(), now())).lastrowid
    settings = Settings(root_path=str(tmp_path), db_path=str(tmp_path / "test.sqlite3"), llm_model="test", llm_base_url="http://llm/v1")
    business = Mock()
    business.match_disease.return_value = {"code": "dr"}
    business.patient.return_value = {"id": "case", "case_no": "0001"}
    business.crf_snapshot.return_value = snapshot()
    state = {"version": "1", "case_status": "2", "values": {}, "forms": []}
    business.current_case.side_effect = lambda *a, **kw: copy.deepcopy(state)
    def save(case_id, changes, *a, **kw):
        assert kw["case_status"] == "2"
        state["values"].update(copy.deepcopy(changes)); return {"code": 200}
    business.save.side_effect = save
    business.attach_metadata.return_value = {"file_key": "object-key", "url": "http://objects/image.jpg", "file_name": "image.jpg", "file_size": 5, "file_type": "jpg"}
    @contextmanager
    def render(path):
        yield [(path, 1)]
    def update(task_id, status, stage=None, **values):
        with repo.connection() as c:
            all_values = {"status": status, "stage": stage or status, **values}
            c.execute("UPDATE tasks SET " + ",".join(k+"=?" for k in all_values) + " WHERE id=?", (*all_values.values(), task_id))
    pipeline = Pipeline(repo, settings, business, render, update, Mock())
    llm = Mock(return_value=proposal())
    def propose(phase, inputs):
        if phase == "group_reports":
            pages = inputs["ocr"]["pages"]
            return {"reports": [{"title": "report", "pages": [x["page"] for x in pages], "uncertain": False}]}
        if phase == "route_forms":
            codes = list(inputs["form_index"])
            return {"routes": [{"report_id": report["id"], "form_codes": codes, "uncertain": False} for report in inputs["reports"]]}
        return llm(phase, inputs)
    with patch.object(main, "repo", repo), patch.object(main, "settings", settings), patch.object(main, "business", business), patch.object(main, "get_pipeline", return_value=pipeline), patch("app.pipeline.OCRAdapter.extract", return_value={"text": "Age: 56", "model": "paddle", "pages": []}), patch("app.pipeline.LLMClient.propose", side_effect=propose):
        yield pipeline, task_id, business, state, llm


def test_import_log_during_processing(runtime):
    from fastapi.testclient import TestClient

    pipeline, task, *_ = runtime
    client = TestClient(main.app)
    url = f"/api/tasks/{task}/log.txt"
    assert client.get(f"/api/tasks/{task + 1}/log.txt").status_code == 404
    main.update_task(task, "ai_suggesting")
    pipeline.repo.save_event("config.updated", {"key": "unrelated-config"})
    pipeline.repo.save_event("other.task", {"data": "unrelated-task"}, task + 1)
    with pipeline.repo.connection() as db:
        db.executemany("INSERT INTO events(task_id,kind,payload_json,created_at) VALUES(?,?,?,?)",
                       [(task, "import.step", json.dumps({"step": f"step-{i:03d}"}), now()) for i in range(125)])
    first = client.get(url)
    assert first.status_code == 200
    assert first.headers["content-type"] == "text/plain; charset=utf-8"
    assert first.headers["cache-control"] == "no-store"
    assert first.headers["content-disposition"].startswith(f'attachment; filename="import-{task}-')
    assert first.headers["content-disposition"].endswith('.txt"')
    text = first.content.decode("utf-8-sig")
    assert "AI 建议" in text and "unrelated-" not in text
    assert text.count("import.step") == 125
    assert text.index("step-000") < text.index("step-124")
    assert "write.interrupted" not in text
    pipeline.repo.save_event("write.interrupted", {"reason": "模拟中断"}, task)
    main.update_task(task, "api_failed", error_code="save_failed", error_message="第 2 批失败")
    second = client.get(url).text
    assert "write.interrupted" in second and "模拟中断" in second
    assert "save_failed" in second and "第 2 批失败" in second
    assert "events" not in main.fetch_task(task)


def test_import_log_includes_full_pipeline(runtime):
    from fastapi.testclient import TestClient

    pipeline, task, business, *_ = runtime
    business.attach_metadata.return_value["url"] += "?signature=private"
    pipeline.run(task)
    pipeline.issue(task, "example", {"message": "复核说明"})
    main.audit(task, "retry_matching", new={"reason": "人工重试"})
    response = TestClient(main.app).get(f"/api/tasks/{task}/log.txt")
    assert response.status_code == 200
    for value in ("导入成功", "Age: 56", "OCR evidence", "case.update.verified",
                  "复核说明", "人工重试", "object-key", "中文分组", '"actual_value": 56',
                  '"input":', '"output":', '"candidates":', '"actual":', "日志结束"):
        assert value in response.text
    assert "signature=private" not in response.text
    assert "payload_json" not in main.fetch_task(task)["write_batches"][0]


def test_complete_existing_case_pipeline(runtime):
    pipeline, task, b, state, llm = runtime
    pipeline.run(task)
    assert pipeline.task(task)["status"] == "succeeded"
    assert state["values"]["age"] == 56
    b.recognize_project_image.assert_not_called()
    b.create_patient.assert_not_called()
    b.attach_metadata.assert_called_once()
    assert b.attach_metadata.call_args.kwargs["forms"] == []
    b.link_image.assert_called_once()
    with pipeline.repo.connection() as c:
        assert json.loads(c.execute("SELECT values_json FROM case_snapshots").fetchone()[0]) == {}
        assert c.execute("SELECT status FROM write_batches").fetchone()[0] == "verified"
        phases = [row[0] for row in c.execute("SELECT phase FROM ai_runs ORDER BY id")]
    assert "group_reports" not in phases
    assert "suggest" in phases


def test_matching_start_is_recorded_at_ai_entry_and_preserved_through_batches(runtime):
    pipeline, task, business, state, llm = runtime
    assert pipeline.task(task)["matching_started_at"] is None
    observed = []
    def suggest(*args):
        observed.append(pipeline.task(task)["matching_started_at"])
        return proposal()
    llm.side_effect = suggest
    with patch("app.pipeline.now", return_value="2026-11-27T07:00:00+00:00"):
        pipeline.run(task)
    assert observed and set(observed) == {"2026-11-27T07:00:00+00:00"}
    assert pipeline.task(task)["matching_started_at"] == observed[0]
    assert main.list_tasks(bucket="all", page=1, page_size=50)["items"][0]["matching_started_at"] == observed[0]
    assert main.fetch_task(task)["matching_started_at"] == observed[0]


def test_matching_retry_updates_start_but_ocr_and_write_retries_preserve_it(runtime):
    pipeline, task, business, state, llm = runtime
    with patch("app.pipeline.now", return_value="2026-11-27T07:00:00+00:00"):
        pipeline.run(task)
    with patch("app.pipeline.now", return_value="2026-11-27T08:00:00+00:00"):
        pipeline.run(task, "matching")
    assert pipeline.task(task)["matching_started_at"] == "2026-11-27T08:00:00+00:00"
    for mode in ("ocr", "write"):
        with patch("app.pipeline.now", return_value="2026-11-27T09:00:00+00:00"):
            pipeline.run(task, mode)
        assert pipeline.task(task)["matching_started_at"] == "2026-11-27T08:00:00+00:00"


def test_new_case_uses_exact_unique_number(runtime):
    p, task, b, state, llm = runtime
    b.patient.return_value = None; b.create_patient.return_value = {"id": "new"}
    p.run(task)
    b.create_patient.assert_called_once_with("0001", {"code": "dr"})
    assert b.save.call_args.args[0] == "new"


def test_many_reports_each_suggest_once_then_finish(runtime):
    p, task, b, state, llm = runtime
    source = Path(p.task(task)["path"])
    pages = list(range(1, 28))

    @contextmanager
    def render(path):
        yield [(source, page) for page in pages]

    p.render = render

    def propose(phase, inputs):
        if phase == "group_reports":
            return {"reports": [{"title": f"report {page}", "pages": [page], "uncertain": False} for page in pages]}
        if phase == "route_forms":
            return {"routes": [{"report_id": report["id"], "form_codes": list(inputs["form_index"]), "uncertain": False} for report in inputs["reports"]]}
        reports = inputs.get("reports") or [inputs["report"]]
        candidates = [proposal(source_page=report["pages"][0])["candidates"][0] for report in reports]
        return {"primary_form_code": "form", "candidates": candidates, "issues": []}

    with patch("app.pipeline.LLMClient.propose", side_effect=propose) as calls:
        p.run(task)
    assert p.task(task)["status"] == "succeeded"
    assert calls.call_count == len(pages) + 1  # one grouping call and one suggestion call per report
    b.save.assert_called_once()
    with p.repo.connection() as c:
        runs = c.execute("SELECT round_no,input_json,status FROM ai_runs WHERE phase='suggest' ORDER BY id").fetchall()
    assert len(runs) == len(pages)
    assert [json.loads(run["input_json"])["report"]["pages"][0] for run in runs] == pages
    assert all("reports" not in json.loads(run["input_json"]) for run in runs)
    assert all(run["round_no"] == 0 and run["status"] == "completed" for run in runs)


def test_pdf_falls_back_to_individual_pages_when_report_grouping_fails(runtime):
    p, task, b, state, llm = runtime
    source = Path(p.task(task)["path"])
    pages = [1, 2]

    @contextmanager
    def render(path):
        yield [(source, page) for page in pages]

    p.render = render

    def propose(phase, inputs):
        if phase == "group_reports":
            raise LLMError("ai_request_failed", "grouping unavailable")
        if phase == "route_forms":
            return {"routes": [{"report_id": report["id"], "form_codes": list(inputs["form_index"]), "uncertain": False} for report in inputs["reports"]]}
        return proposal(source_page=inputs["report"]["pages"][0])

    with patch("app.pipeline.LLMClient.propose", side_effect=propose):
        p.run(task)

    assert p.task(task)["status"] == "succeeded"
    b.save.assert_called_once()
    assert state["values"] == {"age": 56}
    with p.repo.connection() as c:
        written = json.loads(c.execute("SELECT proposal_json FROM field_candidates WHERE decision='verified'").fetchone()[0])
        assert {s["source_page"] for s in written["sources"]} == {1, 2}
        groups = json.loads(c.execute("SELECT report_groups_json FROM tasks WHERE id=?", (task,)).fetchone()[0])
        fallback_events = c.execute("SELECT count(*) FROM events WHERE task_id=? AND kind='reports.grouping_fallback'", (task,)).fetchone()[0]
    assert [group["pages"] for group in groups] == [[1], [2]]
    assert all(group["uncertain"] for group in groups)
    assert fallback_events == 1


def test_lab_report_catalog_is_filtered_to_ocr_evidence(runtime):
    p, task, b, state, llm = runtime
    snap = snapshot()
    snap["template"]["properties"][0]["properties"].extend([
        {"code": "labTest", "name": "Laboratory", "data_type": "array", "show_type": "coll", "properties": [
            {"code": "glucose", "name": "葡萄糖", "data_type": "number"},
            {"code": "unrelated", "name": "病理结论", "data_type": "string"},
        ]},
    ])
    snap["schema"]["properties"].update({"glucose": {"type": "number"}, "unrelated": {"type": "string"}})
    prompt_fields = p.compact_field_catalog(snap)
    assert "glucose" in prompt_fields
    assert "unrelated" in prompt_fields


def test_single_page_suggestion_omits_single_report_scope_text():
    prompt = suggestion_system_prompt("suggest", {"report": {"pages": [1]}})
    assert prompt == SYSTEM_PROMPT
    assert "本次只处理 report 指定的一份报告" not in prompt
    assert "candidates 只包含有 OCR 证据支持的匹配字段" in prompt


def test_empty_candidate_retry_allows_no_matching_field():
    prompt = suggestion_system_prompt("suggest", {"retry_instruction": True})
    assert "若目录中没有适配字段，保留空 candidates" in prompt
    assert "不得为了避免空结果而选择不匹配字段或猜测字段 ID" in prompt


def test_invalid_candidate_retry_requests_other_supported_fields():
    prompt = suggestion_system_prompt("suggest", {"retry_instruction": "invalid_candidates"})
    assert "不要重复输出 null 或占位值" in prompt
    assert "一个日期缺失不能阻止输出其他已识别结果" in prompt


def test_multi_page_single_report_keeps_report_scope_text():
    prompt = suggestion_system_prompt("suggest", {"report": {"pages": [4, 5]}})
    assert "本次只处理 report 指定的一份报告" in prompt


def test_model_catalog_drops_local_only_metadata_but_keeps_options_and_units(runtime):
    p, *_ = runtime
    catalog = p.compact_field_catalog(snapshot(repeat=True, coll=True))
    assert all("form_code" not in field for field in catalog.values())
    assert all("has_unit" not in field and "required" not in field and "show_type" not in field and "repeat_mode" not in field for field in catalog.values())
    assert catalog["age"]["label"] == "Age"
    assert catalog["age"]["data_type"] == "number"
    snap_with_unit = snapshot()
    snap_with_unit["template"]["properties"][0]["properties"][0]["unit"] = "岁"
    assert p.compact_field_catalog(snap_with_unit)["age"]["unit"] == "岁"
    assert catalog["sex"]["options"] == [{"key": "M", "label": "Male"}, {"key": "F", "label": "Female"}]
    assert catalog["flags"]["multiple"] is True
    assert catalog["sex"]["multiple"] is False
    assert catalog["sex"]["repeat_group"].startswith("r")


def test_form_batches_keep_complete_forms_as_units(runtime):
    p, *_ = runtime
    snap = two_form_snapshot()
    settings = p.s
    settings.llm_context_length = 16384
    catalog = p.compact_field_catalog(snap)
    groups = [{"id": "pages-1", "title": "image", "pages": [1], "uncertain": False}]
    pages = [{"page": 1, "text": "姓名 张三；检验结果 阳性"}]
    batches, _ = p.suggest_batches(groups, pages, catalog, {"values": {}}, snap, LLMClient(settings))
    assert len(batches) == 1
    units, inputs, mode = batches[0]
    assert mode == "suggest"
    assert {unit["form_code"] for unit in units} == {"patientForm", "labForm"}
    assert set(inputs["fields"]) == {"name", "result"}

    groups = [
        {"id": "pages-1", "title": "image", "pages": [1], "uncertain": False},
        {"id": "pages-2", "title": "image", "pages": [2], "uncertain": False},
    ]
    pages = [{"page": 1, "text": "姓名 张三"}, {"page": 2, "text": "检验结果 阳性"}]
    batches, _ = p.suggest_batches(groups, pages, catalog, {"values": {}}, snap, LLMClient(settings))
    assert len(batches) == 2
    assert [inputs["report"]["id"] for _, inputs, _ in batches] == ["pages-1", "pages-2"]


def test_large_form_routes_all_fields_then_restores_full_options(runtime):
    p, *_ = runtime
    snap = many_field_snapshot()
    settings = p.s
    catalog = p.compact_field_catalog(snap)
    groups = [{"id": "pages-1", "title": "image", "pages": [1], "uncertain": False}]
    pages = [{"page": 1, "text": "检查结果：阳性"}]
    batches, budget = p.suggest_batches(groups, pages, catalog, {"values": {}}, snap, LLMClient(settings))
    assert len(batches) == 1
    units, route_inputs, mode = batches[0]
    assert mode == "route_fields"
    assert len(route_inputs["fields"]) == 501  # the complete form is routed, never sliced at 500
    assert "options" not in route_inputs["fields"]["field0"]
    detailed = p.detail_batches(units[0], ["field0"], pages, {"values": {}}, snap, LLMClient(settings), budget)
    assert len(detailed) == 1
    _, detail_inputs, detail_mode = detailed[0]
    assert detail_mode == "suggest"
    assert detail_inputs["fields"]["field0"]["options"] == [{"key": "A", "label": "阳性"}, {"key": "B", "label": "阴性"}]


def test_large_form_two_stage_pipeline_maps_candidate_and_keeps_full_options(runtime):
    p, task, *_ = runtime
    snap = many_field_snapshot()
    catalog = p.compact_field_catalog(snap)
    calls = []
    def ai_run(task_id, client, phase, round_no, inputs):
        calls.append((phase, inputs))
        if phase == "route_forms":
            return {"routes": [{"report_id": "pages-1", "form_codes": ["bigForm"], "uncertain": False}]}
        if phase == "route_fields":
            assert len(inputs["fields"]) == 501
            return {"field_ids": ["field0"], "coverage_complete": False, "unresolved_evidence": ["未映射证据"]}
        assert len(inputs["fields"]) == 501  # incomplete routing expands to the complete form
        assert inputs["fields"]["field0"]["options"][0]["label"] == "阳性"
        return {"candidates": [{"field_id": "field0", "raw_value": "阳性", "proposed_value": "A", "source_page": 1, "source_text": "阳性", "confidence": .95, "action": "fill", "reason": "OCR option match", "issue_codes": []}], "issues": []}
    p.ai_run = ai_run
    p.stage = Mock()
    group = {"id": "pages-1", "title": "image", "pages": [1], "uncertain": False}
    final, issues = p.evaluate_reports(task, LLMClient(p.s), snap, {"values": {}}, [{"page": 1, "text": "检查结果：阳性"}], [group])
    assert [phase for phase, _ in calls] == ["route_fields", "suggest"]
    assert final[0]["field_id"] == "field0"
    assert final[0]["form_code"] == "bigForm"
    assert final[0]["final_value"] == "A"
    assert any(issue["code"] == "field_route_incomplete" for issue in issues)


def test_model_field_and_form_codes_are_recovered_from_local_catalog(runtime):
    p, *_ = runtime
    fields = field_index(snapshot())
    normalized = p.enrich_candidate_forms({"candidates": [{"field_id": "age"}]}, fields)
    assert normalized["candidates"][0]["form_code"] == "form"
    assert normalized["primary_form_code"] == "form"


def test_uncertain_form_route_expands_to_all_forms(runtime):
    p, task, *_ = runtime
    snap = two_form_snapshot()
    catalog = p.compact_field_catalog(snap)
    form_index = p.compact_form_index(snap)
    group = {"id": "pages-1", "title": "image", "pages": [1], "uncertain": False}
    p.ai_run = Mock(return_value={"routes": [{"report_id": "pages-1", "form_codes": ["labForm"], "uncertain": True}]})
    result = p.route_forms(task, LLMClient(p.s), snap, [{"page": 1, "text": "结果 阳性"}], [group], form_index, list(form_index))
    assert set(result["pages-1"]) == set(form_index)


def test_form_routing_sends_only_one_report_per_call(runtime):
    p, task, *_ = runtime
    snap = two_form_snapshot()
    form_index = p.compact_form_index(snap)
    groups = [
        {"id": "pages-1", "title": "first", "pages": [1], "uncertain": False},
        {"id": "pages-2", "title": "second", "pages": [2], "uncertain": False},
    ]
    pages = [{"page": 1, "text": "姓名 evidence"}, {"page": 2, "text": "化验结果 evidence"}]
    calls = []

    def ai_run(task_id, client, phase, round_no, inputs):
        calls.append(inputs)
        report = inputs["reports"][0]
        code = "patientForm" if report["id"] == "pages-1" else "labForm"
        return {"routes": [{"report_id": report["id"], "form_codes": [code], "uncertain": False}]}

    p.ai_run = ai_run
    result = p.route_forms(task, LLMClient(p.s), snap, pages, groups, form_index, list(form_index))

    assert [call["reports"][0]["id"] for call in calls] == ["pages-1", "pages-2"]
    assert [page["page"] for call in calls for page in call["ocr"]["pages"]] == [1, 2]
    assert result == {"pages-1": ["patientForm"], "pages-2": ["labForm"]}


def test_invalid_empty_candidate_retry_preserves_valid_first_response(runtime):
    p, task, *_ = runtime
    calls = []

    def ai_run(task_id, client, phase, round_no, inputs):
        calls.append(round_no)
        if round_no == 0:
            return {"primary_form_code": None, "candidates": [], "issues": []}
        raise LLMError("ai_output_invalid", "retry response did not match schema")

    p.ai_run = ai_run
    p.stage = Mock()
    group = {"id": "pages-1", "title": "image", "pages": [1], "uncertain": False}
    final, issues = p.evaluate_reports(
        task,
        LLMClient(p.s),
        snapshot(),
        {"values": {}},
        [{"page": 1, "text": "No field evidence"}],
        [group],
    )

    assert calls == [0, 1]
    assert final == []
    retry_issue = next(issue for issue in issues if issue["code"] == "ai_output_invalid")
    assert "保留首轮结果" in retry_issue["message"]
    assert not any("本批完整表单未获得有效建议" in issue.get("message", "") for issue in issues)


def test_invalid_candidate_output_retries_three_times_then_recovers(runtime):
    p, task, *_ = runtime
    calls = []

    def ai_run(task_id, client, phase, round_no, inputs):
        if phase == "route_forms":
            return {"routes": [{"report_id": "pages-1", "form_codes": ["form"], "uncertain": False}]}
        calls.append((round_no, inputs.get("retry_instruction")))
        if round_no < 3:
            raise LLMError("ai_output_invalid", "malformed candidate")
        return proposal()

    p.ai_run = ai_run
    p.stage = Mock()
    group = {"id": "pages-1", "title": "image", "pages": [1], "uncertain": False}
    final, issues = p.evaluate_reports(
        task,
        LLMClient(p.s),
        snapshot(),
        {"values": {}},
        [{"page": 1, "text": "Age: 56"}],
        [group],
    )

    assert calls == [(0, None), (1, "invalid_output"), (2, "invalid_output"), (3, "invalid_output")]
    assert final[0]["field_id"] == "age"
    assert not any(issue["code"] == "ai_output_invalid" for issue in issues)


def test_invalid_candidate_output_after_three_retries_becomes_review_issue(runtime):
    p, task, *_ = runtime
    calls = []

    def ai_run(task_id, client, phase, round_no, inputs):
        if phase == "route_forms":
            return {"routes": [{"report_id": "pages-1", "form_codes": ["form"], "uncertain": False}]}
        calls.append(round_no)
        raise LLMError("ai_output_invalid", "malformed candidate")

    p.ai_run = ai_run
    p.stage = Mock()
    group = {"id": "pages-1", "title": "image", "pages": [1], "uncertain": False}
    final, issues = p.evaluate_reports(
        task,
        LLMClient(p.s),
        snapshot(),
        {"values": {}},
        [{"page": 1, "text": "Age: 56"}],
        [group],
    )

    assert calls == [0, 1, 2, 3]
    assert final == []
    assert any(issue["code"] == "ai_output_invalid" and "本批完整表单未获得有效建议" in issue["message"] for issue in issues)


@pytest.mark.parametrize("failure_code", ["ai_output_truncated", "ai_request_timeout"])
def test_truncated_batch_is_split_and_retried(runtime, failure_code):
    p, task, b, state, llm = runtime
    source=Path(p.task(task)["path"])
    pages=list(range(1,5))
    @contextmanager
    def render(path):
        yield [(source,page) for page in pages]
    p.render=render
    suggest_calls=[]
    def propose(phase,inputs):
        if phase=='group_reports':
            return {'reports':[{'title':'one report','pages':pages,'uncertain':False}]}
        if phase=='route_forms':
            return {'routes':[{'report_id':report['id'],'form_codes':list(inputs['form_index']),'uncertain':False} for report in inputs['reports']]}
        if phase!='suggest':
            return {'field_ids':list(inputs.get('fields',{})),'coverage_complete':True,'unresolved_evidence':[]}
        suggest_calls.append(inputs)
        if len(suggest_calls)==1:
            raise LLMError(failure_code,'output cap or read timeout reached')
        reports=inputs.get('reports',[inputs.get('report')])
        return {'primary_form_code':'form','candidates':[proposal(source_page=report['pages'][0])['candidates'][0] for report in reports],'issues':[]}
    with patch('app.pipeline.LLMClient.propose',side_effect=propose):
        p.run(task)
    assert len(suggest_calls)==3
    assert p.task(task)['status']=='succeeded'
    assert {x["disposition"] for x in main.fetch_task(task)["assessments"]} == {"auto", "duplicate"}
    assert state["values"] == {"age": 56}
    b.save.assert_called_once()
    with p.repo.connection() as c:
        statuses=[x[0] for x in c.execute("select status from ai_runs where phase='suggest' order by id")]
        assert c.execute("select count(*) from events where task_id=? and kind='ai.suggest.batch_split'",(task,)).fetchone()[0]==1
    assert statuses==['failed','completed','completed']


def test_each_reports_repeat_occurrence_survives_storage_and_write_retry(runtime):
    p, task, business, state, _ = runtime
    snap = snapshot(repeat=True)
    business.crf_snapshot.return_value = snap
    source = Path(p.task(task)["path"])

    @contextmanager
    def render(path):
        yield [(source, 1), (source, 2), (source, 3)]

    p.render = render

    def propose(phase, inputs):
        if phase == "group_reports":
            return {"reports": [
                {"title": "first report with continuation", "pages": [1, 2], "uncertain": False},
                {"title": "second report", "pages": [3], "uncertain": False},
            ]}
        assert inputs["report"]["pages"] in ([1, 2], [3])
        assert [page["page"] for page in inputs["ocr"]["pages"]] == inputs["report"]["pages"]
        return proposal(source_page=inputs["report"]["pages"][0])

    with patch("app.pipeline.LLMClient.propose", side_effect=propose):
        p.run(task)

    assert len(state["values"]["form"]) == 2
    with p.repo.connection() as c:
        rows = c.execute("SELECT report_id,decision FROM field_candidates WHERE task_id=? ORDER BY report_id", (task,)).fetchall()
    assert [(row["report_id"], row["decision"]) for row in rows] == [("pages-1-2", "verified"), ("pages-3", "verified")]
    p.retry_write(task, p.task(task))
    assert len(state["values"]["form"]) == 2


def test_report_failure_does_not_block_other_report_suggestions(runtime):
    p, task, *_ = runtime
    snap = snapshot()
    pages = [{"page": 1, "text": "Age: 56"}, {"page": 2, "text": "Age: 56"}]
    groups = [
        {"id": "pages-1", "title": "first", "pages": [1], "uncertain": False},
        {"id": "pages-2", "title": "second", "pages": [2], "uncertain": False},
    ]
    calls = []

    def ai_run(task_id, client, phase, round_no, inputs):
        calls.append(inputs["report"]["id"])
        if inputs["report"]["id"] == "pages-1":
            raise LLMError("ai_request_timeout", "timed out")
        return proposal(source_page=2)

    p.ai_run = ai_run
    p.stage = Mock()
    final, issues = p.evaluate_reports(task, LLMClient(p.s), snap, {"values": {}}, pages, groups)

    assert calls == ["pages-1", "pages-2"]
    assert [item["source_page"] for item in final] == [2]
    assert [(issue["code"], issue["report"]["id"]) for issue in issues if issue["code"] == "ai_request_timeout"] == [("ai_request_timeout", "pages-1")]


def test_suggestion_batches_split_at_page_boundaries_and_keep_report_pages(runtime):
    p, task, b, state, llm = runtime
    s=p.s
    s.llm_context_length=4096
    snap=snapshot()
    pages=[{"page":n,"text":"检查记录" * 110} for n in range(1,5)]
    groups=[{"id":f"pages-{n}","title":f"report {n}","pages":[n],"uncertain":False} for n in range(1,5)]
    batches,budget=p.suggest_batches(groups,pages,p.compact_field_catalog(snap),{"values":{}},snap,LLMClient(s))
    assert len(batches)>1
    assert all(estimate_text_tokens(canonical_json(inputs)) <= budget for _,inputs,_ in batches)
    assert [unit["report"]["pages"][0] for batch,_,_ in batches for unit in batch] == [1,2,3,4]


def test_suggest_schema_sends_ollama_context_and_disables_slow_thinking():
    client=LLMClient(Settings(llm_model="qwen3.5:9b",llm_base_url="http://ollama:11434/v1",llm_context_length=262144))
    response=httpx.Response(200,request=httpx.Request('POST','http://ollama:11434/v1/chat/completions'),json={"choices":[{"message":{"content":"{\"ok\":true}"}}]})
    with patch("app.ai.httpx.post",return_value=response) as post:
        assert client.complete_json(system="JSON only",user={"synthetic":"sample"},phase="test")=={"ok":True}
    body=post.call_args.kwargs["json"]
    assert body["options"]["num_ctx"] >= 4096
    assert body["options"]["num_ctx"] < 262144
    assert body["think"] is False
    assert body["max_tokens"] == 131072


@pytest.mark.parametrize('base,expected_key', [
    ('http://ollama:11434/v1', 'think'),
    ('http://lmstudio:1234/v1', 'reasoning_effort'),
    ('https://dashscope.aliyuncs.com/compatible-mode/v1', 'enable_thinking'),
    ('https://api.deepseek.com/v1', 'thinking'),
])
def test_thinking_mode_is_configurable_and_disabled_by_default(base, expected_key):
    settings=Settings(llm_provider='local' if ('ollama' in base or 'lmstudio' in base) else 'cloud', llm_model='test', llm_base_url=base, llm_context_length=16384, llm_api_key='test-key')
    response=httpx.Response(200,request=httpx.Request('POST',base+'/chat/completions'),json={'choices':[{'message':{'content':'{"ok":true}'}}]})
    with patch('app.ai.httpx.post',return_value=response) as post:
        assert LLMClient(settings).complete_json(system='JSON only',user={'synthetic':True},phase='test') == {'ok':True}
    body=post.call_args.kwargs['json']
    expected_off = {'thinking': {'type':'disabled'}, 'reasoning_effort':'none'}.get(expected_key, False)
    assert body[expected_key] == expected_off
    if 'lmstudio' in base:
        assert body['response_format']['type'] == 'json_schema'
    else:
        assert body['response_format'] == {'type':'json_object'}
    if expected_key == 'reasoning_effort':
        assert body['chat_template_kwargs']['enable_thinking'] is False
    settings.llm_enable_thinking=True
    with patch('app.ai.httpx.post',return_value=response) as post:
        LLMClient(settings).complete_json(system='JSON only',user={'synthetic':True},phase='test')
    body=post.call_args.kwargs['json']
    expected_on = {'thinking': {'type':'enabled'}, 'reasoning_effort':'high'}.get(expected_key, True)
    assert body[expected_key] == expected_on
    if expected_key == 'reasoning_effort':
        assert body['chat_template_kwargs']['enable_thinking'] is True
        assert body['response_format']['type'] == 'json_schema'
        assert 'options' not in body


def test_thinking_setting_defaults_off_and_accepts_saved_boolean():
    settings=Settings()
    assert settings.llm_enable_thinking is False
    settings.apply({'llm_enable_thinking':True})
    assert settings.public()['llm_enable_thinking'] is True
    settings.apply({'llm_enable_thinking':'false'})
    assert settings.llm_enable_thinking is False


def test_lookup_failure_never_creates_case(runtime):
    p, task, b, state, llm = runtime
    b.patient.side_effect = AdapterError("patient_lookup_ambiguous", "query failed")
    p.run(task)
    b.create_patient.assert_not_called(); b.save.assert_not_called()
    assert p.task(task)["status"] == "patient_unmatched"


def test_readback_mismatch_is_failure(runtime):
    p, task, b, state, llm = runtime
    b.save.side_effect = lambda *a, **kw: {"code": 200}
    p.run(task)
    assert p.task(task)["status"] == "api_failed"
    assert p.task(task)["verify_status"] == "failed"
    p.run(task)
    assert b.save.call_count == 1


def test_empty_ocr_retains_image_and_never_calls_ai(runtime):
    p, task, b, state, llm = runtime
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "", "pages": []}): p.run(task)
    llm.assert_not_called(); b.save.assert_not_called()
    with p.repo.connection() as c: assert c.execute("SELECT count(*) FROM task_images").fetchone()[0] == 1


def test_known_field_uses_catalog_form_and_flags_mismatch(runtime):
    p, task, b, state, llm = runtime
    bad=proposal(); bad["candidates"][0]["form_code"]="unknown"; llm.return_value=bad
    p.run(task)
    b.save.assert_not_called()
    assert llm.call_count == 1
    assert p.task(task)["status"] == "needs_review"


def test_review_candidates_wait_for_adjudication(runtime):
    p, task, b, state, llm = runtime
    llm.return_value = proposal(action="review")
    p.run(task)
    b.save.assert_not_called()
    result = main.fetch_task(task)
    assert result["status"] == "needs_review"
    assert result["issues"][0]["issue_code"] == "semantic_uncertain"
    assert llm.call_count == 1 and not result["write_batches"]


def test_semantic_convergence_keeps_one_issue(runtime):
    p, task, b, state, llm = runtime
    llm.return_value = proposal(issue_codes=["semantic_uncertain"], action="review")
    p.run(task)
    assert p.task(task)["status"] == "needs_review"
    assert llm.call_count == 1
    with p.repo.connection() as c:
        assert c.execute("SELECT count(*) FROM review_issues WHERE status='open'").fetchone()[0] == 1


def test_flat_disagreement_preserves_existing_value(runtime):
    p, task, b, state, llm = runtime
    state["values"]["age"] = 40
    p.run(task)
    assert state["values"]["age"] == 40
    assert main.fetch_task(task)["issues"][0]["issue_code"] == "value_conflict"


def test_re_evaluation_edits_own_occurrence_without_duplicating(runtime):
    p, task, b, state, llm = runtime
    b.crf_snapshot.return_value = snapshot(True,True)
    state["values"]["form"] = [{"age": 12, "form_seq": "seq1"}]
    p.run(task); p.run(task)
    assert state["values"]["form"] == [{"age":12,"form_seq":"seq1"},{"age":56,"form_seq":"seq2"}]


def test_schema_change_during_ai_restarts_suggestion(runtime):
    p, task, b, state, llm = runtime
    old=snapshot(); new=copy.deepcopy(old); new["version_number"]="2"
    b.crf_snapshot.side_effect=[old,new,new,new]
    p.run(task)
    assert llm.call_count == 2
    assert p.task(task)["schema_version"] == "2"
    b.save.assert_called_once()


def test_unversioned_schema_change_during_ai_restarts_suggestion(runtime):
    p, task, b, state, llm = runtime
    old = snapshot()
    old["version_number"] = "unknown"
    new = copy.deepcopy(old)
    new["schema"]["properties"]["age"]["description"] = "Updated age definition"
    new["schema_hash"] = digest(new["schema"])
    new["snapshot_hash"] = digest([new["schema_hash"], new["template_hash"], new["dict_hash"]])
    b.crf_snapshot.side_effect = [old, new, new, new]
    p.run(task)
    assert llm.call_count == 2
    assert p.task(task)["schema_version"] == "unknown"
    assert p.task(task)["schema_hash"] == new["snapshot_hash"]
    b.save.assert_called_once()


def test_attachment_failure_is_visible_but_valid_fields_are_saved(runtime):
    p, task, b, state, llm = runtime
    b.link_image.side_effect=AdapterError("attachment_failed","configuration")
    p.run(task)
    b.save.assert_called_once(); assert p.task(task)["status"] == "succeeded_with_issues"


def test_manual_resolve_checks_type_and_preserves_evidence(runtime):
    p, task, b, state, llm = runtime
    llm.return_value=proposal(issue_codes=["semantic_uncertain"])
    p.run(task)
    issue=main.fetch_task(task)["issues"][0]
    payload=main.ResolvePayload(candidate_id=issue["payload"]["candidate_id"], source_page=1, instance_id="scalar", operator_id="reviewer", fields=[main.ManualField(form_code="form",field_id="age",value=57)])
    result=main.resolve_issue(task,issue["id"],payload)
    assert result["issues"][0]["status"] == "resolved"
    assert state["values"]["age"] == 57
    assert any(x["field_id"] == "age" and x["actual_value_json"] == "57" for x in result["fields"])
    assert main.fetch_task(task)["case_snapshot"]["values"] == {}


@pytest.mark.parametrize('value,good', [(0,True),(False,False),(131,False),("abc",False),(float('nan'),False)])
def test_number_validation(value,good):
    field=normalize_fields(snapshot())[0]
    assert (validate_value(field,value)[1] is None) is good


def test_enum_and_date_contracts():
    fields={f["field_id"]:f for f in normalize_fields(snapshot(True))}
    assert fields['sex']['form_code']=='form'
    assert validate_value(fields['sex'],'Male') == ('M',None)
    assert validate_value(fields['sex'],['Male','Female'])[1] == 'enum_unmapped'
    assert validate_value(fields['flags'],['Beta','Alpha']) == ('B,A',None)
    assert same_value(fields['flags'],'A,B','B,A')
    assert validate_value({'data_type':'date'},'2020-01-01T00:00:00') == ('2020-01-01',None)
    assert validate_value({'data_type':'date'},'2020-01-01 00:00:00') == ('2020-01-01',None)
    assert validate_value({'data_type':'date'},'2020-01-01T12:00:00')[1] == 'type_invalid'
    assert validate_value({'data_type':'date'},'2026-02-30')[1] == 'type_invalid'
    assert validate_value({'data_type':'date-time'},'2026-11-16 12:30')[1] == 'type_invalid'


def test_unit_values_can_be_validated_more_than_once():
    field = {"field_id": "rbc", "data_type": "string", "show_type": "input", "has_unit": "Y", "unit": "/HP"}
    wrapped, error = validate_value(field, "无")
    assert (wrapped, error) == ({"value": "无"}, None)
    assert validate_value(field, wrapped) == ({"value": "无"}, None)
    assert validate_value(field, {"value": "无", "unit": "mismatch"})[1] == "type_invalid"


def test_date_picker_serialization_is_normalized_at_write_boundary():
    field = {"field_id": "visit_date", "data_type": "string", "show_type": "date"}
    assert validate_value(field, "2020-11-25T00:00:00") == ("2020-11-25", None)
    changes, _ = build_changes(
        {"visit_date": field},
        [{"field_id": "visit_date", "final_value": "2020-11-25T00:00:00"}],
        {"values": {}},
    )
    assert changes == {"visit_date": "2020-11-25"}
    assert same_value(field, "2020-11-25", "2020-11-25T00:00:00")


def test_verified_write_normalizes_date_picker_with_string_metadata(runtime):
    p, task, business, state, _ = runtime
    snap = build_snapshot(
        {"code": "dr", "version_number": "1", "form_id": "form"},
        {"properties": {"visit_date": {"type": "string"}}},
        {"properties": [{"code": "form", "name": "就诊信息", "show_type": "group", "properties": [
            {"code": "visit_date", "name": "入院日期", "data_type": "string", "show_type": "date"}
        ]}]},
        [],
    )
    business.crf_snapshot.return_value = snap
    p.save_verified(task, {"code": "dr"}, snap, {"version": "1", "case_status": "2", "values": {}}, [
        {"field_id": "visit_date", "form_code": "form", "final_value": "2020-11-25T00:00:00"}
    ], operator="manual")
    assert business.save.call_args.args[1] == {"visit_date": "2020-11-25"}
    assert state["values"]["visit_date"] == "2020-11-25"


def test_repeat_group_date_fields_are_normalized_before_serialization():
    snap = build_snapshot(
        {"code": "dr", "version_number": "1", "form_id": "form"},
        {"properties": {"visit": {"type": "array", "items": {"properties": {
            "admit": {"type": "string"}, "discharge": {"type": "string"}
        }}}}},
        {"properties": [{"code": "visit", "name": "就诊信息", "data_type": "array", "show_type": "row", "properties": [
            {"code": "admit", "name": "入院日期", "data_type": "string", "show_type": "date"},
            {"code": "discharge", "name": "出院日期", "data_type": "string", "show_type": "date"},
        ]}]},
        [],
    )
    catalog = field_index(snap)
    changes, _ = build_changes(catalog, [
        {"field_id": "admit", "final_value": "2020-11-25T00:00:00", "report_id": "pages-13"},
        {"field_id": "discharge", "final_value": "2020-12-01T00:00:00", "report_id": "pages-13"},
    ], {"values": {}})
    assert changes["visit"] == [{"admit": "2020-11-25", "discharge": "2020-12-01"}]


def test_invalid_repeat_field_does_not_block_other_valid_fields(runtime):
    p, task, b, state, llm = runtime
    snap = snapshot(repeat=True)
    group = snap["template"]["properties"][0]
    group["properties"].extend([
        {"code": "rbc", "name": "红细胞", "data_type": "string", "show_type": "input", "has_unit": "Y", "unit": "/HP"},
        {"code": "test_date", "name": "检查日期", "data_type": "date", "show_type": "date"},
    ])
    snap["schema"]["properties"]["form"]["items"]["properties"].update({
        "rbc": {"type": "string"},
        "test_date": {"type": "string"},
    })
    b.crf_snapshot.return_value = snap

    candidates = [
        {**proposal()["candidates"][0], "source_text": "年龄 56"},
        {**proposal()["candidates"][0], "field_id": "rbc", "raw_value": "无", "proposed_value": "无", "source_text": "红细胞 无"},
        {**proposal()["candidates"][0], "field_id": "test_date", "raw_value": "2020", "proposed_value": "2020", "source_text": "检查日期 2020"},
    ]
    llm.return_value = {"primary_form_code": "form", "candidates": candidates, "issues": []}

    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "年龄 56 红细胞 无 检查日期 2020"}):
        p.run(task)

    b.save.assert_called_once()
    assert state["values"]["form"] == [{"age": 56, "rbc": {"value": "无"}}]
    assert p.task(task)["status"] == "succeeded_with_issues"
    assert any(issue["issue_code"] == "type_invalid" and issue["field_id"] == "test_date" for issue in main.fetch_task(task)["issues"])


def test_write_skips_invalid_value_and_unmet_dependency_in_same_row(runtime):
    p, task, b, state, _ = runtime
    snap = snapshot(repeat=True)
    children = snap["template"]["properties"][0]["properties"]
    children[2]["depend_on"] = {"field_code": "sex", "value": "F"}
    b.crf_snapshot.return_value = snap
    candidates = [
        {"field_id": code, "form_code": "form", "final_value": value, "report_id": "pages-1", "disposition": "auto"}
        for code, value in [("age", 56), ("sex", "invalid"), ("flags", "A")]
    ]

    changes = p.save_verified(task, {"code": "dr"}, snap, state, candidates)
    p.finish(task, bool(changes))

    b.save.assert_called_once()
    assert state["values"] == {"form": [{"age": 56}]}
    assert p.task(task)["imported_field_count"] == 1
    assert p.task(task)["status"] == "succeeded_with_issues"
    assert {(issue["issue_code"], issue["field_id"]) for issue in main.fetch_task(task)["issues"]} == {
        ("enum_unmapped", "sex"), ("field_dependency_invalid", "flags")
    }
    assert all(issue["payload"]["write_blocked"] for issue in main.fetch_task(task)["issues"])


@pytest.mark.parametrize("field_id,value,repeat,expected", [
    ("age", "invalid", False, "候选值不符合字段类型"),
    ("sex", "invalid", False, "候选值无法匹配字段的允许选项"),
    ("missing", 56, False, "写入前字段已不在当前 CRF 中"),
    ("age", 56, True, "自增组原值结构无效"),
])
def test_all_candidates_blocked_exposes_reason_without_submitting(runtime, field_id, value, repeat, expected):
    p, task, b, state, _ = runtime
    b.crf_snapshot.return_value = snapshot(repeat=repeat)
    if repeat:
        state["values"]["form"] = "invalid rows"
    candidates = [{"field_id": field_id, "field_label": field_id, "form_code": "form",
                   "final_value": value, "confidence": 1, "report_id": "pages-1", "disposition": "auto"}]
    with patch.object(p, "evaluate_reports", return_value=(candidates, [])):
        p.run(task)

    b.save.assert_not_called()
    result = main.fetch_task(task)
    assert result["status"] == "needs_review"
    assert result["error_code"] == "write_validation_blocked"
    assert expected in result["error_message"]
    assert expected in result["status_message"]
    assert result["imported_field_count"] == 0
    assert all(issue["payload"]["write_blocked"] for issue in result["issues"])


def test_initial_value_validation_exposes_reason(runtime):
    p, task, b, _, llm = runtime
    llm.return_value = proposal(proposed_value="invalid")
    p.run(task)
    b.save.assert_not_called()
    result = main.fetch_task(task)
    assert result["error_code"] == "write_validation_blocked"
    assert "age：候选值不符合字段类型" in result["status_message"]


def test_repeat_group_normalizes_existing_date_values_before_append():
    snap = build_snapshot(
        {"code": "dr", "version_number": "1", "form_id": "form"},
        {"properties": {"visit": {"type": "array", "items": {"properties": {
            "admit": {"type": "string"}, "discharge": {"type": "string"}, "note": {"type": "string"}
        }}}}},
        {"properties": [{"code": "visit", "name": "就诊信息", "data_type": "array", "show_type": "row", "properties": [
            {"code": "admit", "name": "入院日期", "data_type": "string", "show_type": "date"},
            {"code": "discharge", "name": "出院日期", "data_type": "string", "show_type": "date"},
            {"code": "note", "name": "备注", "data_type": "string", "show_type": "input"},
        ]}]},
        [],
    )
    catalog = field_index(snap)
    changes, _ = build_changes(catalog, [
        {"field_id": "admit", "final_value": "2021-01-02", "report_id": "pages-3"},
        {"field_id": "discharge", "final_value": "2021-01-05", "report_id": "pages-3"},
    ], {"values": {"visit": [
        {"admit": "2020-11-25T00:00:00", "discharge": "2020-12-01T00:00:00", "note": "preserve"}
    ]}})

    assert changes["visit"] == [
        {"admit": "2020-11-25", "discharge": "2020-12-01", "note": "preserve"},
        {"admit": "2021-01-02", "discharge": "2021-01-05"},
    ]


def test_report_groups_must_cover_every_page_once_and_in_order():
    pages = [{"page": n, "text": f"page {n}"} for n in range(1, 4)]
    groups = report_groups({"reports": [
        {"title": "report A", "pages": [1, 2], "uncertain": False},
        {"title": "report B", "pages": [3], "uncertain": False},
    ]}, pages)
    assert [g["id"] for g in groups] == ["pages-1-2", "pages-3"]
    with pytest.raises(LLMError, match="覆盖全部 OCR 页"):
        report_groups({"reports": [{"title": "only", "pages": [1, 2], "uncertain": False}]}, pages)


def test_scalar_conflict_across_reports_keeps_both_for_review():
    catalog = {"age": {"field_id": "age", "form_code": "form", "data_type": "number"}}
    def item(value, report_id, page):
        return {"field_id": "age", "form_code": "form", "proposed_value": value, "final_value": value,
                "report_id": report_id, "report_title": report_id, "report_pages": [page], "source_page": page}
    results = [
        ({"id": "a", "title": "A", "pages": [1]}, {"candidates": [item(67, "a", 1)]}, [item(67, "a", 1)]),
        ({"id": "b", "title": "B", "pages": [2]}, {"candidates": [item(73, "b", 2)]}, [item(73, "b", 2)]),
    ]
    final, issues = reconcile_reports(catalog, results)
    assert not final and len(issues) == 2
    assert issues[0]["code"] == "cross_report_conflict"


def test_disabled_recognizer_never_makes_network_call():
    with patch('app.adapters.httpx.post') as post:
        with pytest.raises(AdapterError,match='旧系统识别'): BusinessAdapter(Settings()).recognize_project_image()
        post.assert_not_called()


def test_llm_sessions_are_independent_and_key_never_public():
    s=Settings(llm_provider='cloud',llm_base_url='https://llm.invalid/v1',llm_model='test',llm_api_key='test-secret')
    client=LLMClient(s)
    response=httpx.Response(200,request=httpx.Request('POST','https://llm.invalid/v1/chat/completions'),json={'choices':[{'message':{'content':json.dumps(proposal())}}]})
    with patch('app.ai.httpx.post',return_value=response) as post:
        client.propose('suggest',{'ocr':'evidence'}); client.propose('dispute',{'ocr':'evidence','candidates':proposal()})
        assert all(len(x.kwargs['json']['messages']) == 2 for x in post.call_args_list)
        assert post.call_args.kwargs['headers']['Authorization']=='Bearer test-secret'
    assert 'test-secret' not in json.dumps(s.public())
    assert 'llm_api_key' not in s.public()


def test_migration_is_repeatable_and_keeps_history(tmp_path):
    repo=Repository(str(tmp_path/'old.sqlite3'))
    repo.save_event('old',{'id':1}); repo.init(); repo.init()
    assert repo.get_events()[0]['kind']=='old'


@pytest.mark.parametrize('payload',[None,{'code':403,'data':[]},{'data':{}},{'data':[{'id':'x'}]}])
def test_unsafe_lookup_never_returns_absence(payload):
    adapter=BusinessAdapter(Settings())
    adapter._get_project_json=Mock(return_value=payload)
    with pytest.raises(AdapterError): adapter.patient('dr','0001',{'code':'dr'})


def test_low_confidence_and_missing_evidence_are_held_with_reasons(runtime):
    p, task, b, state, llm = runtime
    llm.return_value = proposal(confidence=.2, source_text="different OCR", action="review")
    p.run(task)
    b.save.assert_not_called()
    assert set(main.fetch_task(task)["assessments"][0]["reasons"]) >= {"evidence_uncertain", "semantic_uncertain"}


def test_illegal_value_is_not_sent_even_in_best_effort_mode(runtime):
    p, task, b, state, llm = runtime
    llm.return_value = proposal(age="invalid")
    p.run(task)
    b.save.assert_not_called()
    assert any(x["issue_code"] == "type_invalid" for x in main.fetch_task(task)["issues"])


def test_row_group_generates_real_sequence_and_preserves_it_on_replay():
    snap = snapshot(True)
    group = snap["template"]["properties"][0]
    group["properties"].insert(0, {"code": "form_num", "required": "Y", "ref_code": "form.form_seq", "items": [{"key": "seq1"}, {"key": "seq2"}]})
    catalog = {x["field_id"]: x for x in normalize_fields(snap)}
    final = [{"field_id": "age", "final_value": 56, "report_id": "pages-1"}]
    changes, positions = build_changes(catalog, final, {"values": {"form": [{"age": 40, "form_seq": "seq1"}]}})
    assert changes["form"][1] == {"age": 56, "form_seq": "seq2"}
    again, _ = build_changes(catalog, final, {"values": changes}, positions)
    assert again == changes


def test_missing_required_child_does_not_block_other_row_fields(runtime):
    p, task, b, state, llm = runtime
    snap = snapshot(repeat=True)
    snap["schema"]["properties"]["form"]["items"]["properties"]["urinalysisDateDate"] = {"type": "string"}
    snap["template"]["properties"][0]["properties"].append({
        "code": "urinalysisDateDate", "name": "检查日期", "data_type": "date",
        "show_type": "date", "required": "Y",
    })
    b.crf_snapshot.return_value = snap
    llm.return_value = proposal()

    p.run(task)

    b.save.assert_called_once()
    assert state["values"]["form"] == [{"age": 56}]
    assert p.task(task)["status"] == "succeeded_with_issues"
    assert any(
        issue["issue_code"] == "required_field_missing" and issue["field_id"] == "urinalysisDateDate"
        for issue in main.fetch_task(task)["issues"]
    )


def test_missing_date_only_candidate_retries_and_writes_other_repeat_fields(runtime):
    p, task, b, state, llm = runtime
    snap = snapshot(repeat=True)
    snap["schema"]["properties"]["form"]["items"]["properties"]["urinalysisDateDate"] = {"type": "string"}
    snap["template"]["properties"][0]["properties"].append({
        "code": "urinalysisDateDate", "name": "检查日期", "data_type": "date",
        "show_type": "date", "required": "Y",
    })
    b.crf_snapshot.return_value = snap
    invalid = proposal()
    invalid["candidates"][0].update({"field_id": "urinalysisDateDate", "raw_value": None, "proposed_value": None, "action": "review", "issue_codes": ["MISSING_DATE"]})
    llm.side_effect = [invalid, proposal()]

    p.run(task)

    assert llm.call_count == 2
    assert state["values"]["form"] == [{"age": 56}]
    assert p.task(task)["status"] == "succeeded_with_issues"
    assert any(
        issue["issue_code"] == "required_field_missing" and issue["field_id"] == "urinalysisDateDate"
        for issue in main.fetch_task(task)["issues"]
    )

@pytest.mark.parametrize("extra,reasons", [
    ({"confidence": .2}, {"low_confidence"}),
    ({"action": "review"}, {"semantic_uncertain"}),
    ({"source_text": ""}, {"evidence_uncertain"}),
    ({"source_page": 9}, {"evidence_uncertain"}),
    ({"confidence": .2, "action": "review", "source_text": "missing"},
     {"low_confidence", "semantic_uncertain", "evidence_uncertain"}),
])
def test_c01_uncertainty_stays_out_of_requests(runtime, extra, reasons):
    p, task, b, state, llm = runtime
    llm.return_value = proposal(**extra)
    p.run(task)
    p.run(task, mode="write")
    b.save.assert_not_called()
    result = main.fetch_task(task)
    assert len(result["assessments"]) == 1
    assert reasons <= set(result["assessments"][0]["reasons"])
    assert result["issues"][0]["payload"]["candidate"]["proposed_value"] == 56
    assert result["status"] == "needs_review"


def test_c02_conflict_keeps_independent_field(runtime):
    p, task, b, state, llm = runtime
    state["values"]["age"] = 40
    llm.return_value["candidates"].append(proposal("F", field_id="sex", source_text="Female")["candidates"][0])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "Age: 56 Female"}):
        p.run(task)
    p.run(task, mode="write")
    assert state["values"] == {"age": 40, "sex": "F"}
    b.save.assert_called_once()
    assert b.save.call_args.args[1] == {"sex": "F"}
    assert main.fetch_task(task)["issues"][0]["payload"]["candidate"]["current_value"] == 40


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("swap", [False, True])
def test_c03_no_mixed_pair(runtime, reverse, swap):
    p, task, b, state, _ = runtime
    @contextmanager
    def render(path):
        yield [(path, 1), (path, 2)]
    p.render = render
    def propose(phase, inputs):
        if phase == "group_reports":
            return {"reports": [{"title": str(n), "pages": [n], "uncertain": False} for n in (1, 2)]}
        page = inputs["report"]["pages"][0]
        first = (page == 1) != reverse
        high = first != swap
        return {"issues": [], "candidates": [
            proposal(value, field_id=code, source_page=page, source_text=str(value), confidence=score)["candidates"][0]
            for code, value, score in [("age", 56 if first else 57, .99 if high else .91),
                                       ("sex", "M" if first else "F", .91 if high else .99)]]}
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "56 M 57 F"}), patch("app.pipeline.LLMClient.propose", side_effect=propose):
        p.run(task)
    b.save.assert_not_called()
    result = main.fetch_task(task)
    assert len(result["assessments"]) == 4
    assert {x["source_page"] for x in result["issues"] if x["issue_code"] == "cross_report_conflict"} == {1, 2}


def test_c04_same_report_retains_both_objects(runtime):
    p, task, b, state, llm = runtime
    llm.return_value["candidates"].append(proposal(57, source_text="Age: 57")["candidates"][0])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "Age: 56 Age: 57"}):
        p.run(task)
    b.save.assert_not_called()
    result = main.fetch_task(task)
    assert {x["candidate"]["proposed_value"] for x in result["assessments"]} == {56, 57}
    assert len({x["payload"]["candidate_id"] for x in result["issues"]}) == 2


def test_c05_retry_reassess_confirm_and_leave_blank(runtime):
    p, task, b, state, llm = runtime
    llm.return_value = proposal(action="review")
    llm.return_value["candidates"].append(proposal("M", field_id="sex", action="review")["candidates"][0])
    for mode in ("full", "write", "write", "matching"):
        p.run(task, mode=mode)
    b.save.assert_not_called()
    result = main.fetch_task(task)
    assert len({a["round_no"] for a in result["assessments"]}) == 2
    for issue in result["issues"]:
        if issue["status"] != "open":
            continue
        action = "confirm" if issue["field_id"] == "age" else "leave_blank"
        payload = main.ResolvePayload(action=action, candidate_id=issue["payload"]["candidate_id"],
                                      source_page=1, instance_id="scalar", operator_id="reviewer")
        resolved = main.resolve_issue(task, issue["id"], payload)
        with pytest.raises(main.HTTPException):
            main.resolve_issue(task, issue["id"], payload)
    assert all(x["resolved_by"] == "reviewer" and x["resolution"]["source_page"] == 1
               and x["resolution"]["schema_version"] == "1"
               for x in resolved["issues"] if x["status"] == "resolved")
    p.run(task, mode="matching")
    p.run(task, mode="write")
    b.save.assert_called_once()
    assert state["values"] == {"age": 56}
    assert not [x for x in main.fetch_task(task)["issues"] if x["status"] == "open"]


def review_request(issue, action, **kwargs):
    candidate = issue["payload"]["candidate"]
    return main.ResolvePayload(action=action, candidate_id=issue["payload"]["candidate_id"],
                               instance_id=candidate["instance_id"], source_page=1,
                               operator_id="qa", expected_value=candidate["current_value"], **kwargs)


def test_review_stale_value_cannot_be_replayed(runtime):
    p, task, business, state, llm = runtime
    state["values"]["age"] = 40
    p.run(task)
    issue = main.fetch_task(task)["issues"][0]
    old = review_request(issue, "confirm")
    state["values"]["age"] = 42
    for _ in range(2):
        with pytest.raises(main.HTTPException) as exc:
            main.resolve_issue(task, issue["id"], old)
        assert exc.value.status_code == 409
    business.save.assert_not_called()
    fresh = main.fetch_task(task)["issues"][0]
    main.resolve_issue(task, fresh["id"], review_request(fresh, "confirm"))
    assert state["values"]["age"] == 56
    business.save.assert_called_once()


def test_two_decisions_on_one_target_survive_reassessment(runtime):
    p, task, business, state, llm = runtime
    llm.return_value["candidates"].append(proposal(57, source_text="Age: 57")["candidates"][0])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "Age: 56 Age: 57"}):
        p.run(task)
    for issue in main.fetch_task(task)["issues"]:
        action = "confirm" if issue["payload"]["candidate"]["final_value"] == 57 else "leave_blank"
        main.resolve_issue(task, issue["id"], review_request(issue, action))
    main.re_evaluate(task)
    p.run(task, mode=p.task(task)["processing_mode"])
    result = main.fetch_task(task)
    assert not any(x["status"] == "open" for x in result["issues"])
    assert [x["disposition"] for x in result["assessments"][:2]] == ["adjudicated"] * 2
    business.save.assert_called_once()
    assert state["values"] == {"age": 57}


def test_review_rejects_unbound_or_invalid_edits(runtime):
    p, task, business, state, llm = runtime
    llm.return_value = proposal("bad")
    p.run(task)
    issue = main.fetch_task(task)["issues"][0]
    for action in ("confirm", "acknowledge", "link_image"):
        with pytest.raises(main.HTTPException):
            main.resolve_issue(task, issue["id"], review_request(issue, action))
    edit = review_request(issue, "save", fields=[main.ManualField(form_code="form", field_id="age", value=999)])
    for changes in ({"candidate_id": -1}, {"instance_id": "other"}, {"source_page": 3}, {}):
        with pytest.raises(main.HTTPException):
            main.resolve_issue(task, issue["id"], edit.model_copy(update=changes))
    business.save.assert_not_called()
    edit.fields[0].value = 56
    main.resolve_issue(task, issue["id"], edit)
    assert state["values"] == {"age": 56}


def test_conflict_holds_section_and_dependents_but_not_other_sections(runtime):
    p, task, business, state, llm = runtime
    spec = snapshot()
    spec["template"]["properties"][0]["properties"][2]["depend_on"] = {"field_code": "sex", "value": "M"}
    business.crf_snapshot.return_value = spec
    state["values"]["sex"] = "M"
    llm.return_value["candidates"].extend([
        proposal("F", field_id="sex", source_text="Female")["candidates"][0],
        proposal("A", field_id="flags", source_text="Alpha")["candidates"][0]])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "Age: 56 Female Alpha"}):
        p.run(task)
    assert state["values"] == {"age": 56, "sex": "M"}
    assert {i["field_id"] for i in main.fetch_task(task)["issues"]} == {"sex", "flags"}


def test_repeat_review_targets_task_row(runtime):
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = snapshot(True)
    state["values"] = {"form": [{"age": 61}]}
    llm.return_value["candidates"].append(proposal("M", field_id="sex", action="review")["candidates"][0])
    p.run(task)
    issue = main.fetch_task(task)["issues"][0]
    main.resolve_issue(task, issue["id"], review_request(issue, "confirm"))
    p.run(task, mode="write")
    assert state["values"] == {"form": [{"age": 61}, {"age": 56, "sex": "M"}]}


def test_v01_reproduces_offline_outputs(tmp_path):
    import os
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1]
    audit_dir = root / "docs" / "import-audit-20261215"
    subprocess.run([sys.executable, "-B", str(audit_dir / "replay_phase1.py"), "--output", str(tmp_path)],
                   cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(root)}, check=True)
    for name in ["summary.md", "comparison.csv", "config.json"]:
        assert (tmp_path / name).read_text() == (audit_dir / "phase1" / name).read_text()
