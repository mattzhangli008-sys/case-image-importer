from app.ai import stage_profile
from app.config import Settings
from app.crf import build_snapshot
from app.decisions import select_candidates
from app.db import Repository
from app.adapters import validate_structured_ocr


def snapshot():
    return build_snapshot(
        {"code": "d", "version_number": "1", "form_id": "f"},
        {"properties": {"age": {"type": "number"}, "note": {"type": "string"}}},
        {"properties": [{"code": "basic", "name": "基本", "show_type": "group", "properties": [
            {"code": "age", "name": "年龄", "data_type": "number"},
            {"code": "note", "name": "备注", "data_type": "string"},
        ]}]},
        [],
    )


def test_unknown_phase_is_closed_and_registered_budget_is_exact():
    assert stage_profile("unknown")["enable_thinking"] is False
    profile = stage_profile("temporal_matching")
    assert profile["target_effort"] == "high"
    assert profile["total_generation_tokens"] == 10240


def test_public_config_exposes_effective_stage_profiles():
    public = Settings().public()
    assert public["llm_stage_profiles"]["ocr_transcribe"]["temperature"] == 0.0
    assert public["llm_stage_profiles"]["cross_form_review"]["thinking_budget_tokens"] == 8192


def test_cross_form_source_cannot_replace_same_form_policy():
    selected, issues = select_candidates(snapshot(), [{
        "candidate_id": "c1", "field_id": "age", "form_code": "basic",
        "source_form_code": "other", "proposed_value": 42, "confidence": 1,
        "source_page": 1, "source_text": "年龄 42",
    }])
    assert selected == []
    assert issues[0]["code"] == "cross_form_review_required"


def test_source_report_and_page_assignment_are_persisted(tmp_path):
    repo = Repository(str(tmp_path / "importer.sqlite3"))
    with repo.connection() as con:
        con.execute("INSERT INTO files(path,disease_dir,patient_no,name,size,mtime_ns,sha256,mime,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?,?,?,?)", ("/tmp/a.png", "d", "p", "a.png", 1, 1, "sha", "image/png", "t", "t"))
        file_id = con.execute("SELECT id FROM files").fetchone()[0]
        con.execute("INSERT INTO tasks(file_id,status,stage,idempotency_key,created_at,updated_at) VALUES(?,?,?,?,?,?)", (file_id, "discovered", "discovered", "key", "t", "t"))
        task_id = con.execute("SELECT id FROM tasks").fetchone()[0]
    repo.freeze_source_report(task_id, "/tmp", [{"file_id": file_id, "page": 1}], "freeze")
    repo.save_page_assignment(task_id, 1, {"form_code": "basic", "certainty": "determined", "evidence": {"cell_id": "c1"}})
    with repo.connection() as con:
        assert con.execute("SELECT COUNT(*) FROM source_reports WHERE task_id=?", (task_id,)).fetchone()[0] == 1
        assert con.execute("SELECT form_code FROM page_form_assignments WHERE task_id=?", (task_id,)).fetchone()[0] == "basic"


def test_structured_ocr_quality_flags_bad_table_positions():
    quality = validate_structured_ocr({"tables": [{"cells": [
        {"cell_id": "a", "row": 1, "column": 1, "text": "x"},
        {"cell_id": "b", "row": 1, "column": 1, "text": "y"},
    ]}]})
    assert quality["status"] == "uncertain"
    assert "cell_duplicate_position" in quality["issues"]
