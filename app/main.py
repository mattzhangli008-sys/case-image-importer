from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import tempfile
import threading
import uuid
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .adapters import AdapterError, BusinessAdapter, ensure_disease_directories, merge_crf_fields, system_candidates
from .config import Settings
from .crf import normalize_fields
from .db import Repository, now
from .import_log import render_import_log
from .page_images import numbered_page_group
from .scanner import Scanner


settings = Settings.from_env()
repo = Repository(settings.db_path)
persisted_settings = repo.load_settings()
if persisted_settings:
    settings.apply(persisted_settings)
# Explicit LLM environment variables take precedence over saved UI values.
# This lets a changed .env actually select the development provider on restart.
settings.apply({key: os.environ[env] for key, env in {
    "llm_provider": "IMPORT_LLM_PROVIDER", "llm_base_url": "IMPORT_LLM_BASE_URL",
    "llm_model": "IMPORT_LLM_MODEL", "llm_api_key": "IMPORT_LLM_API_KEY",
    "llm_dispute_rounds": "IMPORT_LLM_DISPUTE_ROUNDS", "llm_timeout_sec": "IMPORT_LLM_TIMEOUT_SEC",
    "llm_context_length": "IMPORT_LLM_CONTEXT_LENGTH",
    "llm_enable_thinking": "IMPORT_LLM_ENABLE_THINKING",
    "llm_unknown_phase_thinking": "IMPORT_LLM_UNKNOWN_PHASE_THINKING",
    "llm_policy_version": "IMPORT_LLM_POLICY_VERSION",
    "llm_stage_profiles": "IMPORT_LLM_STAGE_PROFILES",
}.items() if env in os.environ})
scanner = Scanner(repo, settings)
business = BusinessAdapter(settings)
with repo.connection() as connection:
    last_import_control = connection.execute("SELECT kind FROM events WHERE kind IN ('import.started','import.paused') ORDER BY id DESC LIMIT 1").fetchone()
# Pause is a runtime control. A fresh importer process should resume automatic
# processing so newly discovered patients do not wait for a manual scan.
running = True
worker_task = None
scan_task = None
watch_scan_task = None
watcher = None
subscribers: set[asyncio.Queue] = set()
main_loop: asyncio.AbstractEventLoop | None = None
scan_requested: asyncio.Event | None = None
task_locks = [threading.Lock() for _ in range(64)]


@contextmanager
def task_lock(task_id: int):
    """Serialize processing and deletion for the same task."""
    lock = task_locks[task_id % len(task_locks)]
    with lock:
        yield


def unlink_file(target: Path) -> None:
    """Delete a source file, clearing Windows' read-only bit when needed."""
    try:
        target.unlink()
    except PermissionError:
        # Files copied from shares, archives, or download folders can retain
        # the DOS read-only attribute. Windows rejects unlink() until it is
        # cleared; retry once so a genuinely locked file still reports an
        # error to the caller.
        try:
            target.chmod(target.stat().st_mode | stat.S_IWRITE)
        except FileNotFoundError:
            return
        target.unlink()


def emit(kind: str, payload: dict, task_id: int | None = None):
    repo.save_event(kind, payload, task_id)
    event = {"type": kind, "task_id": task_id, **payload}
    def publish():
        for queue in list(subscribers):
            with suppress(asyncio.QueueFull):
                queue.put_nowait(event)
    if main_loop and main_loop.is_running():
        main_loop.call_soon_threadsafe(publish)
    else:
        publish()


def task_view(row: dict) -> dict:
    if not row:
        return None
    row = dict(row)
    for key in ("payload_json",):
        row.pop(key, None)
    status = row.get("status")
    row["status_label"] = {
        "discovered": "待处理", "queued": "排队中", "ocr_running": "识别中",
        "structured": "结构化处理中", "matched": "已匹配待导入", "importing": "写入中",
        "succeeded": "导入成功", "conflict": "导入冲突", "api_failed": "接口失败",
        "ocr_failed": "识别失败", "disease_unmatched": "未匹配专病库",
        "patient_unmatched": "未匹配患者", "skipped": "已跳过", "unstable": "等待文件稳定",
        "matching": "匹配病例", "schema_loading": "读取 CRF", "case_snapshot": "保存原值快照",
        "collecting_files": "冻结目录文件", "ocr_transcribe": "转录图片文字", "page_form_matching": "匹配图片子表单",
        "temporal_matching": "核对前后阶段", "examination_grouping": "划分检查实例", "extract_fields": "提取字段候选",
        "cross_form_review": "审核跨表单证据", "planning_write": "规划写入", "structured": "整理 OCR 表格",
        "image_uploading": "上传原图", "ai_suggesting": "AI 建议", "dispute_review": "独立争议复核",
        "validating": "校验字段", "verifying": "回读核验", "needs_review": "需要复核",
        "succeeded_with_issues": "已保存有提示",
        "analysis_completed": "分析完成（未写入病例）",
        "scanned_no_fields": "扫描成功，无可录入字段",
    }.get(status, status or "未知")
    if status == "analysis_completed":
        row["status_message"] = "分析结果已保存在本地，业务病例写入数为 0"
    elif status == "scanned_no_fields":
        row["status_message"] = row["status_label"]
    elif status in {"succeeded", "succeeded_with_issues"}:
        row["status_message"] = f"已保存并核验 {row.get('imported_field_count') or 0} 个字段" + ("，有待复核提示" if status == "succeeded_with_issues" else "")
    elif status == "needs_review":
        row["status_message"] = row.get("error_message") or "尚未完成写入核验，请打开详情查看待处理问题"
    elif status in {"api_failed", "ocr_failed", "conflict", "disease_unmatched", "patient_unmatched", "skipped"}:
        row["status_message"] = row.get("error_message") or "处理失败，请打开详情查看原因"
    else:
        row["status_message"] = row["status_label"]
    return row


def fetch_task(task_id: int, *, for_log: bool = False):
    with repo.connection() as c:
        if for_log:
            # Read every section from one SQLite snapshot while a task is running.
            c.execute("BEGIN")
        task = c.execute("SELECT t.*,f.path,f.disease_dir,f.patient_no,f.name,f.sha256,f.mime,f.archived_path FROM tasks t JOIN files f ON f.id=t.file_id WHERE t.id=?", (task_id,)).fetchone()
        if not task:
            return None
        result = task_view(task)
        members = c.execute("SELECT f.path,f.name,m.page FROM report_members m JOIN files f ON f.id=m.file_id WHERE m.task_id=? ORDER BY m.page", (task_id,)).fetchall()
        result["report_members"] = [dict(x) for x in members] or [{"path": task["path"], "name": task["name"], "page": 1}]
        if for_log:
            result["exported_at"] = now()
            result["events"] = [dict(row) for row in c.execute(
                "SELECT id,created_at,kind,payload_json FROM events WHERE task_id=? ORDER BY id",
                (task_id,),
            )]
        result["ocr"] = None
        ocr_row = c.execute("SELECT * FROM ocr_results WHERE task_id=?", (task_id,)).fetchone()
        if ocr_row:
            result["ocr"] = {**dict(ocr_row), "pages": json.loads(ocr_row["pages_json"] or "[]"), "structured": json.loads(ocr_row["structured_json"] or "{}") if "structured_json" in ocr_row.keys() else {}}
        result["ocr_versions"] = [{**dict(x), "output": json.loads(x["output_json"] or "{}")} for x in c.execute("SELECT * FROM ocr_versions WHERE task_id=? ORDER BY page,version", (task_id,)).fetchall()]
        result["fields"] = [dict(x) for x in c.execute("SELECT * FROM field_candidates WHERE task_id=? ORDER BY id", (task_id,)).fetchall()]
        result["issues"] = [{**dict(x), "payload": json.loads(x["payload_json"]), "resolution": json.loads(x["resolution_json"] or "null")} for x in c.execute("SELECT * FROM review_issues WHERE task_id=? ORDER BY id DESC", (task_id,))]
        result["ai_runs"] = [{**dict(x), "input": json.loads(x["input_json"]), "output": json.loads(x["output_json"] or "null")} for x in c.execute("SELECT * FROM ai_runs WHERE task_id=? ORDER BY id", (task_id,))]
        result["images"] = [{**dict(x), "metadata": json.loads(x["metadata_json"]), "form_codes": json.loads(x["form_codes_json"])} for x in c.execute("SELECT * FROM task_images WHERE task_id=? ORDER BY page", (task_id,))]
        result["write_batches"] = []
        columns = "*" if for_log else "id,status,candidates_json,old_values_json,created_at,updated_at"
        for row in c.execute(f"SELECT {columns} FROM write_batches WHERE task_id=? ORDER BY id", (task_id,)):
            batch = dict(row)
            batch["candidate_count"] = len(json.loads(batch["candidates_json"] or "[]"))
            if batch.get("old_values_json") is not None:
                batch["old_values"] = json.loads(batch.pop("old_values_json") or "{}")
            if not for_log:
                del batch["candidates_json"]
            result["write_batches"].append(batch)
        result["source_reports"] = [dict(x) for x in c.execute("SELECT * FROM source_reports WHERE task_id=? ORDER BY id", (task_id,)).fetchall()]
        result["page_form_assignments"] = []
        for row in c.execute("SELECT * FROM page_form_assignments WHERE task_id=? AND version=(SELECT MAX(version) FROM page_form_assignments p2 WHERE p2.task_id=page_form_assignments.task_id AND p2.page=page_form_assignments.page) ORDER BY page", (task_id,)).fetchall():
            item = dict(row)
            item["evidence"] = json.loads(item.pop("evidence_json") or "{}")
            result["page_form_assignments"].append(item)
        result["examinations"] = [dict(x) for x in c.execute("SELECT * FROM examinations WHERE task_id=? ORDER BY id", (task_id,)).fetchall()]
        snapshot = c.execute("SELECT payload_json FROM schema_snapshot_reads WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        result["schema_snapshot"] = json.loads(snapshot["payload_json"]) if snapshot else None
        if snapshot:
            try:
                result["field_definitions"] = [{k: v for k, v in field.items() if k != "parent_definition"} for field in normalize_fields(result["schema_snapshot"])]
            except ValueError:
                result["field_definitions"] = []
        else:
            result["field_definitions"] = []
        original = c.execute("SELECT * FROM case_snapshots WHERE task_id=?", (task_id,)).fetchone()
        result["case_snapshot"] = {**dict(original), "values": json.loads(original["values_json"])} if original else None
        template = c.execute("SELECT schema_json FROM templates WHERE disease_name=? ORDER BY updated_at DESC LIMIT 1", (result["disease_dir"],)).fetchone()
        schema_fields = []
        if template:
            try:
                schema = json.loads(template["schema_json"])
                schema_fields = schema.get("fields", schema.get("items", [])) if isinstance(schema, dict) else []
            except (TypeError, ValueError):
                schema_fields = []
        result["audits"] = [dict(x) for x in c.execute("SELECT * FROM audits WHERE task_id=? ORDER BY id", (task_id,)).fetchall()]
        result["steps"] = []
        for event in c.execute("SELECT payload_json,created_at FROM events WHERE task_id=? AND kind='import.step' ORDER BY id", (task_id,)).fetchall():
            try:
                payload = json.loads(event["payload_json"])
            except (TypeError, ValueError):
                payload = {}
            result["steps"].append({"created_at": event["created_at"], **payload})
        diff = c.execute("SELECT payload_json FROM events WHERE task_id=? AND kind='task.diff' ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        result["diff"] = json.loads(diff["payload_json"]).get("diff", []) if diff else []
        # Keep a complete, field-by-field view for the UI. Older tasks may not
        # have a separate field_matches payload, so derive it from candidates
        # and the latest diff event on read.
        diff_by_id = {str(item.get("field_id")): item for item in result["diff"] if isinstance(item, dict)}
        result["field_matches"] = []
        candidates_by_id = {str(item.get("field_id")): item for item in result["fields"]}
        match_fields = schema_fields or result["fields"]
        for definition in match_fields:
            if not isinstance(definition, dict):
                continue
            field_id = str(definition.get("id") or definition.get("field_id") or definition.get("name") or "")
            if not field_id or field_id == "case_no":
                continue
            field = candidates_by_id.get(field_id, {})
            match = diff_by_id.get(field_id, {})
            result["field_matches"].append({
                **field,
                "field_id": field_id,
                "field_label": definition.get("label") or definition.get("title") or definition.get("name") or field.get("field_label") or field_id,
                "recognized": match.get("recognized", field.get("normalized_value")),
                "current": match.get("current"),
                "kind": match.get("kind", "unmapped" if not field.get("normalized_value") else "pending"),
            })
        return result


def update_task(task_id: int, status: str, stage: str | None = None, **values):
    stage = stage or status
    with repo.connection() as c:
        columns = {"status": status, "stage": stage, "updated_at": now(), **values}
        assignments = ",".join(f"{k}=?" for k in columns)
        c.execute(f"UPDATE tasks SET {assignments} WHERE id=?", (*columns.values(), task_id))
    emit("task.updated", {"status": status, "stage": stage}, task_id)


def audit(task_id: int, action: str, old=None, new=None, operator="local"):
    request_id = str(uuid.uuid4())
    with repo.connection() as c:
        c.execute("INSERT INTO audits(task_id,operator_id,action,old_value_json,new_value_json,request_id,created_at) VALUES(?,?,?,?,?,?,?)", (task_id, operator, action, json.dumps(old, ensure_ascii=False), json.dumps(new, ensure_ascii=False), request_id, now()))
    return request_id


def import_step(task_id: int, name: str, status: str = "completed", **details):
    """Persist a compact, inspectable trace of every import stage."""
    repo.save_event("import.step", {"step": name, "status": status, **details}, task_id)


def is_empty_value(value) -> bool:
    if value is None:
        return True
    if isinstance(value, dict) and "value" in value:
        # Case detail responses wrap unit-aware fields twice: the field
        # envelope contains the stored `{value: ...}` object. Treat the
        # innermost value as the source of truth for fill-empty behavior.
        return is_empty_value(value.get("value"))
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return not any(not is_empty_value(item) for item in value)
    if isinstance(value, dict):
        return not any(not is_empty_value(item) for key, item in value.items() if key not in {
            "id", "uid", "instance_id", "instanceId", "instance_no", "instanceNo",
            "sort", "created_at", "createdAt", "updated_at", "updatedAt", "revision",
            "code", "name", "label", "title",
        })
    return False


def comparable_value(value):
    while isinstance(value, dict) and "value" in value:
        value = value.get("value")
    return value


def candidate_value(value):
    """Decode structured candidate values persisted as JSON text."""
    if isinstance(value, str) and value[:1] in {"{", "["}:
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            pass
    return value


_REPEATABLE_FLAGS = (
    "repeatable", "is_repeatable", "isRepeatable", "multiple", "is_multiple",
    "isMultiple", "allow_multiple", "allowMultiple", "multiple_values",
)


def _same_crf_value(left, right) -> bool:
    return comparable_value(left) == comparable_value(right) or str(comparable_value(left)) == str(comparable_value(right))


def _field_id(definition: dict) -> str:
    return str(definition.get("id") or definition.get("field_id") or definition.get("name") or definition.get("code") or "")


def is_repeatable_definition(definition: dict | None) -> bool:
    """Read repeatability from CRF metadata instead of hard-coding form names."""
    if not isinstance(definition, dict):
        return False
    for key in _REPEATABLE_FLAGS:
        if key in definition:
            value = definition[key]
            if isinstance(value, str):
                if value.strip().lower() in {"true", "1", "yes", "y", "array", "list", "table", "multiple"}:
                    return True
            elif bool(value):
                return True
    for key in ("data_type", "dataType", "type", "show_type", "showType", "cardinality"):
        value = str(definition.get(key) or "").strip().lower()
        if value in {"array", "list", "table", "repeatable", "multiple"} or "array" in value or "repeat" in value:
            return True
    nested = definition.get("items") or definition.get("item") or definition.get("children")
    if isinstance(nested, dict) and (str(nested.get("type") or nested.get("data_type") or "").lower() in {"array", "list", "table"} or is_repeatable_definition(nested)):
        return True
    return False


def _repeatable_definitions(schema: dict | None, current: dict | None) -> dict[str, dict]:
    definitions = {}
    fields = (schema or {}).get("fields", []) if isinstance(schema, dict) else []
    for definition in fields:
        if isinstance(definition, dict):
            definitions[_field_id(definition)] = definition
    for form in ((schema or {}).get("forms") or (schema or {}).get("groups") or []) if isinstance(schema, dict) else []:
        if not isinstance(form, dict) or not is_repeatable_definition(form):
            continue
        form_id = str(form.get("code") or form.get("id") or form.get("form_code") or "")
        if form_id:
            definitions[form_id] = {**definitions.get(form_id, {}), **form, "repeatable": True}
        children = form.get("properties", form.get("fields", []))
        if isinstance(children, dict):
            children = [dict(value, id=key) if isinstance(value, dict) else {"id": key} for key, value in children.items()]
        for child in children or []:
            if isinstance(child, dict) and _field_id(child):
                definitions[_field_id(child)] = {**child, "repeatable": True, "repeat_group": form_id}
    # Some deployments expose repeatability only on the live form group.
    for form in (current or {}).get("forms", []) if isinstance(current, dict) else []:
        if not isinstance(form, dict):
            continue
        form_id = str(form.get("code") or form.get("id") or form.get("form_code") or "")
        if form_id and is_repeatable_definition(form):
            repeatable_form = {**definitions.get(form_id, {}), **form, "repeatable": True}
            definitions[form_id] = repeatable_form
            # A repeated form may expose scalar child fields rather than one
            # array-valued field. Mark those children as belonging to the same
            # repeated occurrence so all report fields advance together.
            children = form.get("properties", form.get("fields", []))
            if isinstance(children, dict):
                children = [dict(value, id=key) if isinstance(value, dict) else {"id": key} for key, value in children.items()]
            for child in children or []:
                if not isinstance(child, dict):
                    continue
                child_id = _field_id(child)
                if child_id:
                    definitions[child_id] = {**child, "repeatable": True, "repeat_group": form_id}
    return {field_id: definition for field_id, definition in definitions.items() if is_repeatable_definition(definition)}


def _array_child_groups(schema: dict | None, current: dict | None) -> dict[str, tuple[str, str]]:
    """Map array child IDs to their parent CRF array and row key.

    The disease API stores an array form as ``[{child: value, ...}]``.  The
    live case detail also exposes the children as flat fields for matching, so
    imports must translate those candidate IDs back into the array row shape
    before calling the disease update endpoint.
    """
    groups: dict[str, tuple[str, str]] = {}

    def add_form(form: dict):
        if not isinstance(form, dict) or not is_repeatable_definition(form):
            return
        parent_id = str(form.get("code") or form.get("id") or form.get("form_code") or "")
        if not parent_id:
            return
        children = form.get("properties", form.get("fields", []))
        if isinstance(children, dict):
            children = [dict(value, id=key) if isinstance(value, dict) else {"id": key} for key, value in children.items()]
        for child in children or []:
            if not isinstance(child, dict):
                continue
            child_id = str(child.get("code") or child.get("id") or child.get("field_id") or child.get("name") or "")
            if not child_id:
                continue
            row_key = child_id.split(".")[-1]
            for key in (child_id, str(child.get("ref_id") or ""), f"{parent_id}.{row_key}"):
                if key:
                    groups[key] = (parent_id, row_key)

    if isinstance(schema, dict):
        for definition in schema.get("fields", []) or []:
            if not isinstance(definition, dict) or not is_repeatable_definition(definition):
                continue
            # JSON schema arrays describe children below items.properties.
            items = definition.get("items") or definition.get("item") or {}
            properties = items.get("properties") if isinstance(items, dict) else None
            if properties is not None:
                add_form({**definition, "properties": properties})
            else:
                add_form(definition)
        for form in (schema.get("forms") or schema.get("groups") or []):
            add_form(form)
    if isinstance(current, dict):
        for form in current.get("forms", []) or []:
            add_form(form)
    return groups


def prepare_array_changes(changes: dict, current: dict | None, schema: dict | None) -> tuple[dict, list[dict]]:
    """Pack flat array child candidates into one occurrence per array form."""
    if not changes:
        return {}, []
    child_groups = _array_child_groups(schema, current)
    if not child_groups:
        return dict(changes), []
    values = (current or {}).get("values", {}) if isinstance(current, dict) else {}
    prepared = {}
    grouped: dict[str, dict[str, object]] = {}
    for field_id, value in changes.items():
        mapping = child_groups.get(str(field_id))
        if mapping and not is_empty_value(value):
            parent_id, row_key = mapping
            grouped.setdefault(parent_id, {})[row_key] = value
        else:
            prepared[field_id] = value

    decisions = []
    for parent_id, row in grouped.items():
        if not row:
            continue
        existing = values.get(parent_id)
        if is_empty_value(existing):
            rows = [row]
            action = "new"
        elif isinstance(existing, list):
            rows = list(existing)
            if any(_same_crf_value(row, old) for old in rows):
                action = "reuse_existing"
            else:
                rows.append(row)
                action = "append"
        elif isinstance(existing, dict):
            rows = [existing]
            if _same_crf_value(row, existing):
                action = "reuse_existing"
            else:
                rows.append(row)
                action = "append"
        else:
            rows = [existing, row]
            action = "append"
        prepared[parent_id] = rows
        decisions.append({"field_id": parent_id, "action": action, "occurrence": len(rows)})
    return prepared, decisions


def prepare_repeatable_changes(changes: dict, current: dict | None, schema: dict | None) -> tuple[dict, list[dict]]:
    """Allocate one new occurrence when a repeatable CRF value is populated.

    The API stores array CRF groups as a field value. Existing non-empty
    occurrences are retained and the recognized occurrence is appended. An
    empty placeholder is reused. The returned decisions are audit-safe and do
    not include clinical values.
    """
    if not changes:
        return {}, []
    values = (current or {}).get("values", {}) if isinstance(current, dict) else {}
    repeatable = _repeatable_definitions(schema, current)
    prepared = dict(changes)
    decisions = []
    for field_id, incoming in changes.items():
        definition = repeatable.get(str(field_id))
        if not definition or is_empty_value(incoming):
            continue
        existing = comparable_value(values.get(field_id))
        if is_empty_value(existing):
            # Keep the API's existing scalar/list shape for the first entry.
            decisions.append({"field_id": str(field_id), "action": "reuse_empty"})
            continue
        if isinstance(existing, list):
            incoming_values = incoming if isinstance(incoming, list) else [incoming]
            additions = [item for item in incoming_values if not any(_same_crf_value(item, old) for old in existing)]
            prepared[field_id] = [*existing, *additions]
            if not additions:
                decisions.append({"field_id": str(field_id), "action": "reuse_existing"})
                continue
        elif isinstance(incoming, list):
            prepared[field_id] = [existing, *incoming]
        else:
            if _same_crf_value(existing, incoming):
                decisions.append({"field_id": str(field_id), "action": "reuse_existing"})
                continue
            prepared[field_id] = [existing, incoming]
        decisions.append({"field_id": str(field_id), "action": "append", "occurrence": len(prepared[field_id])})
    return prepared, decisions


def read_schema(disease_id: str, disease_name: str, project: dict | None = None):
    schema = business.schema(disease_id, disease_name, project) or {}
    if isinstance(schema, list):
        schema = {"version": "remote", "fields": schema}
    if schema.get("fields") or schema.get("items"):
        return schema
    with repo.connection() as c:
        row = c.execute("SELECT schema_json FROM templates WHERE disease_name=? ORDER BY updated_at DESC LIMIT 1", (disease_name,)).fetchone()
    return json.loads(row["schema_json"]) if row else schema


def persisted_attachment(task: dict, path: Path, require_url: bool = False) -> dict | None:
    """Build recognizer metadata from an attachment saved on a prior attempt.

    Project recognition fetches the object itself, so an attachment id without
    its public object URL cannot be reused. Older tasks may have been saved
    before the URL was persisted; callers can request a complete attachment
    and let the upload path repair those records.
    """
    if not task.get("attachment_id"):
        return None
    if require_url and not task.get("attachment_url"):
        return None
    return {
        "file_key": task["attachment_id"],
        "url": task.get("attachment_url"),
        "file_name": task.get("attachment_file_name") or path.name,
        "file_type": task.get("attachment_file_type") or path.suffix.lower().lstrip(".") or "bin",
    }


@contextmanager
def processing_images(path: Path):
    """Yield ``(image_path, page_number)`` for images, screenshot series, or PDFs.

    PDF files remain the scanned source in the database, but the deployed
    recognizer accepts image attachments. Rendering into a temporary directory
    keeps the normal image upload/recognition path unchanged and avoids leaving
    derived files in the user's inbox.
    """
    if isinstance(path, (tuple, list)):
        page_number = 1
        for source in path:
            with processing_images(Path(source)) as rendered:
                for image_path, _ in rendered:
                    yield image_path, page_number
                    page_number += 1
        return
    if path.suffix.lower() != ".pdf":
        group = numbered_page_group(path)
        if group:
            yield tuple((image_path, page_number) for page_number, image_path in enumerate(group, start=1))
            return
        yield ((path, 1),)
        return

    try:
        import fitz
    except ImportError as exc:
        raise AdapterError("pdf_conversion_failed", "未安装 PDF 转图片依赖 PyMuPDF") from exc

    temporary_dir = tempfile.TemporaryDirectory(prefix="case-image-pdf-")
    document = None
    try:
        document = fitz.open(path)
        if document.needs_pass:
            raise AdapterError("pdf_conversion_failed", "PDF 受密码保护，无法转换为图片")
        if document.page_count == 0:
            raise AdapterError("pdf_conversion_failed", "PDF 不包含任何页面")
        matrix = fitz.Matrix(2, 2)

        def pages():
            for page_number, page in enumerate(document, start=1):
                image_path = Path(temporary_dir.name) / f"{path.stem}_page_{page_number:04d}.jpg"
                try:
                    pixmap = page.get_pixmap(matrix=matrix, alpha=False)
                    pixmap.save(str(image_path))
                except Exception as exc:
                    raise AdapterError("pdf_conversion_failed", f"第 {page_number} 页转换失败：{exc}") from exc
                yield image_path, page_number

        yield pages()
    except AdapterError:
        raise
    except Exception as exc:
        raise AdapterError("pdf_conversion_failed", f"PDF 转图片失败：{exc}") from exc
    finally:
        if document is not None:
            document.close()
        temporary_dir.cleanup()


def merge_page_candidates(target: dict[str, dict], candidates: list[dict], page_number: int):
    """Merge one page's candidates while retaining the strongest page value."""
    for candidate in candidates:
        field_id = str(candidate.get("field_id") or "")
        if not field_id:
            continue
        value = candidate.get("normalized_value")
        if value in (None, "", [], {}):
            continue
        candidate = {**candidate, "source_page": page_number}
        current = target.get(field_id)
        if current is None or current.get("normalized_value") in (None, "", [], {}) or float(candidate.get("confidence") or 0) > float(current.get("confidence") or 0):
            target[field_id] = candidate


def get_pipeline():
    from .pipeline import Pipeline
    return Pipeline(repo, settings, business, processing_images, update_task, audit)


def _process_task(task_id: int):
    try:
        task = fetch_task(task_id)
        return get_pipeline().run(task_id, task.get("processing_mode") or "full")
    except Exception as exc:
        # Keep the worker alive without putting OCR/clinical values in logs.
        get_pipeline().issue(task_id, "unexpected", {"message": "任务处理异常", "error_type": type(exc).__name__}, severity="error")
        update_task(task_id, "api_failed", "error", error_code="unexpected", error_message="任务处理异常，请查看阶段状态；未自动重试")


def process_task(task_id: int):
    with task_lock(task_id):
        return _process_task(task_id)


async def worker_loop():
    global running
    while True:
        if running and business.authenticated:
            with repo.connection() as c:
                rows = c.execute("SELECT id FROM tasks WHERE status IN ('discovered','queued') ORDER BY created_at LIMIT ?", (settings.concurrency,)).fetchall()
            for row in rows:
                update_task(row["id"], "queued", "queued")
            if rows:
                await asyncio.gather(*(asyncio.to_thread(process_task, row["id"]) for row in rows))
        await asyncio.sleep(0.5)


async def scan_loop():
    while True:
        await asyncio.sleep(settings.scan_interval_sec)
        with suppress(Exception):
            await asyncio.to_thread(scanner.scan, False)


async def watch_scan_loop():
    """Coalesce filesystem events into prompt incremental scans."""
    while True:
        await scan_requested.wait()
        scan_requested.clear()
        # A copied patient directory can emit many events. Let the batch settle
        # before scanning once, while preserving events that arrive during it.
        await asyncio.sleep(0.25)
        with suppress(Exception):
            await asyncio.to_thread(scanner.scan, False)


def sync_disease_directories():
    try:
        if not settings.auth_token and not (settings.auth_username and settings.auth_password):
            raise AdapterError("auth_not_configured", "请先输入系统用户名和密码完成登录")
        diseases = business.enabled_diseases()
        result = ensure_disease_directories(settings.root_path, diseases)
        repo.save_event("disease_directories.synced", {**result, "source_count": len(diseases)})
        return {**result, "ok": True, "count": len(diseases), "names": [business._project_name(x) for x in diseases]}
    except Exception as exc:
        repo.save_event("disease_directories.sync_failed", {"error": str(exc)})
        return {"ok": False, "message": str(exc)}


@asynccontextmanager
async def lifespan(app):
    global worker_task, scan_task, watch_scan_task, watcher, main_loop, scan_requested
    event_loop = asyncio.get_running_loop()
    main_loop = event_loop
    scan_requested = asyncio.Event()
    Path(settings.root_path).mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(sync_disease_directories)
    with suppress(Exception):
        await asyncio.to_thread(scanner.scan, True)
    worker_task = asyncio.create_task(worker_loop())
    scan_task = asyncio.create_task(scan_loop())
    watch_scan_task = asyncio.create_task(watch_scan_loop())
    try:
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler
        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                # Directory moves are a common way to import a whole patient;
                # they may emit no file event beneath the watched root.
                event_loop.call_soon_threadsafe(scan_requested.set)
        watcher = Observer()
        watcher.schedule(Handler(), settings.root_path, recursive=True)
        watcher.start()
    except Exception:
        watcher = None
    yield
    if watcher:
        watcher.stop(); watcher.join(timeout=2)
    worker_task.cancel(); scan_task.cancel(); watch_scan_task.cancel()
    with suppress(asyncio.CancelledError):
        await worker_task; await scan_task; await watch_scan_task
    main_loop = None
    scan_requested = None


app = FastAPI(title="病例图片自动识别导入工具", version="2.0.0", lifespan=lifespan)
app.mount("/assets", StaticFiles(directory=Path(__file__).parent.parent / "web"), name="assets")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost", "http://127.0.0.1"], allow_methods=["*"], allow_headers=["*"])


class ConfigPayload(BaseModel):
    root_path: str | None = None
    scan_interval_sec: int | None = Field(default=None, ge=5)
    stability_seconds: int | None = Field(default=None, ge=0)
    concurrency: int | None = Field(default=None, ge=1, le=5)
    confidence_threshold: float | None = Field(default=None, ge=0, le=1)
    fill_empty_only: bool | None = None
    replace_existing: bool | None = None
    move_after_success: bool | None = None
    archive_dir: str | None = None
    system_api_url: str | None = None
    business_api_url: str | None = None
    ocr_api_url: str | None = None
    ocr_endpoint: str | None = None
    llm_provider: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None
    llm_dispute_rounds: int | None = Field(default=None, ge=1, le=3)
    llm_timeout_sec: int | None = Field(default=None, ge=5, le=3600)
    llm_context_length: int | None = Field(default=None, ge=4096, le=1048576)
    execution_mode: str | None = None
    ocr_provider: str | None = None
    llm_enable_thinking: bool | None = None
    llm_unknown_phase_thinking: bool | None = None
    llm_policy_version: str | None = None
    llm_stage_profiles: dict | None = None
    attachment_endpoint: str | None = None
    auth_uid: str | None = None
    auth_username: str | None = None
    auth_password: str | None = None
    auth_login_path: str | None = None
    auth_public_key_path: str | None = None
    auth_verify_code: str | None = None


class ConfirmPayload(BaseModel):
    fields: dict[str, object] = {}
    operator_id: str = "local"
    attach: bool | None = None


@app.get("/api/health")
def health():
    return {"status": "ok", "service": "import-agent", "watcher": watcher is not None, "running": running, "dependencies": {"business_api": bool(settings.system_api_url), "ocr": bool(settings.ocr_api_url), "llm": bool(settings.llm_base_url and settings.llm_model)}}


@app.get("/api/config")
def get_config():
    return settings.public()


@app.post("/api/llm/test")
def test_llm():
    from .ai import LLMClient, LLMError
    try:
        result = LLMClient(settings).complete_json(system='Return a JSON object containing {"ok": true}.', user={"purpose": "connection_test", "synthetic": True}, phase="test")
        if result.get("ok") is not True:
            raise LLMError("ai_output_invalid", "连接返回的 JSON 不符合测试约定")
        return {"ok": True, "message": "LLM 连接和 JSON 响应验证成功", "provider": settings.llm_provider, "model": settings.llm_model}
    except LLMError as exc:
        raise HTTPException(502, {"code": exc.code, "message": str(exc)})


@app.put("/api/config")
def put_config(payload: ConfigPayload):
    previous_values = {
        key: getattr(settings, key)
        for key in ("root_path", "system_api_url", "auth_username", "auth_password", "auth_uid")
    }
    try:
        settings.apply(payload.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc))

    changed_values = {key for key, value in previous_values.items() if getattr(settings, key) != value}
    if changed_values & {"system_api_url", "auth_username", "auth_password", "auth_uid"}:
        # A token and uid belong to the previous account/server.  Keep them
        # from being sent while refreshing the disease list for the new one.
        settings.auth_token = ""
        settings.auth_uid = ""
        business._projects = None
        business.authenticated = False
        if "auth_username" in changed_values and payload.auth_password is None:
            settings.auth_password = ""
    repo.save_settings(settings.storage())
    repo.save_event("config.updated", settings.public())
    if changed_values & {"root_path", "system_api_url", "auth_username", "auth_password", "auth_uid"}:
        # The visible disease list is account-specific, so a credential or
        # root change must immediately materialize the corresponding folders.
        sync_disease_directories()
    return settings.public()


@app.post("/api/auth/test")
def test_authentication():
    try:
        business.test_authentication()
    except AdapterError as exc:
        raise HTTPException(400, {"code": exc.code, "message": str(exc)})
    sync = sync_disease_directories()
    return auth_view(sync)


def auth_view(sync):
    return {"ok": business.authenticated, "authenticated": business.authenticated,
            "username": settings.auth_username, "running": running,
            "message": "登录成功" if business.authenticated else "未登录或登录已失效，请输入系统密码登录",
            "diseases": sync}


@app.get("/api/auth/status")
def auth_status():
    return auth_view(sync_disease_directories())


class LoginPayload(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)


@app.post("/api/auth/login")
def login(payload: LoginPayload):
    business.authenticated = False
    business._projects = None
    settings.auth_token = ""
    settings.auth_uid = ""
    settings.auth_username = payload.username.strip()
    settings.auth_password = payload.password
    # Persist the chosen account even on failure; never reuse a previous account.
    repo.save_settings(settings.storage())
    return test_authentication()


@app.post("/api/scan")
def scan(full: bool = True):
    global running
    # A scan is also the trigger for processing newly discovered files.
    running = True
    return scanner.scan(full)


@app.post("/api/import/start")
def start_import():
    global running
    running = True
    repo.save_event("import.started", {})
    return {"running": running}


@app.post("/api/import/pause")
def pause_import():
    global running
    running = False
    repo.save_event("import.paused", {})
    return {"running": running}


@app.post("/api/import/stop-write")
def stop_write():
    """Stop future automatic business writes while retaining local analysis."""
    settings.apply({"execution_mode": "analyze"})
    repo.save_settings(settings.storage())
    repo.save_event("import.write_stopped", {"execution_mode": "analyze"})
    return {"running": running, "execution_mode": settings.execution_mode}


@app.get("/api/tasks")
def list_tasks(status: str | None = None, disease: str | None = None, patient: str | None = None, error_type: str | None = None, bucket: str = Query("all", pattern="^(all|success|failed)$"), page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=500)):
    clauses, params = ["1=1"], []
    for column, value in (("t.status", status), ("f.disease_dir", disease), ("f.patient_no", patient)):
        if value:
            clauses.append(f"{column} LIKE ?" if column != "t.status" else f"{column}=?")
            params.append(f"%{value}%" if column != "t.status" else value)
    if bucket == "success":
        clauses.append("t.status IN ('succeeded','succeeded_with_issues','analysis_completed')")
    elif bucket == "failed":
        clauses.append("t.status IN ('api_failed','ocr_failed','conflict','disease_unmatched','patient_unmatched')")
    if error_type:
        clauses.append("t.error_code=?"); params.append(error_type)
    with repo.connection() as c:
        total = c.execute(f"SELECT COUNT(*) FROM tasks t JOIN files f ON f.id=t.file_id WHERE {' AND '.join(clauses)}", params).fetchone()[0]
        rows = c.execute(f"SELECT t.*,f.path,f.disease_dir,f.patient_no,f.name,f.sha256 FROM tasks t JOIN files f ON f.id=t.file_id WHERE {' AND '.join(clauses)} ORDER BY t.updated_at DESC LIMIT ? OFFSET ?", (*params, page_size, (page - 1) * page_size)).fetchall()
        summary = {x["status"]: x["count"] for x in c.execute("SELECT status,COUNT(*) count FROM tasks GROUP BY status").fetchall()}
    return {"items": [task_view(x) for x in rows], "total": total, "page": page, "page_size": page_size, "summary": summary}


@app.get("/api/tasks/{task_id}")
def get_task(task_id: int):
    value = fetch_task(task_id)
    if not value: raise HTTPException(404, "任务不存在")
    return value


@app.get("/api/tasks/{task_id}/log.txt")
def export_task_log(task_id: int):
    task = fetch_task(task_id, for_log=True)
    if not task:
        raise HTTPException(404, "任务不存在")
    stamp = datetime.fromisoformat(task["exported_at"]).strftime("%Y%m%d-%H%M%S-%f")[:-3] + "Z"
    return StreamingResponse(
        render_import_log(task),
        media_type="text/plain",
        headers={
            "Content-Disposition": f'attachment; filename="import-{task_id}-{stamp}.txt"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/tasks/{task_id}/file")
def task_file(task_id: int):
    task = fetch_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    source = Path(task["path"]).resolve()
    root = Path(settings.root_path).resolve()
    if root not in source.parents or not source.is_file():
        raise HTTPException(404, "源文件不存在")
    return FileResponse(source, filename=source.name, media_type=task.get("mime") or "application/octet-stream")


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: int):
    with task_lock(task_id):
        task = fetch_task(task_id)
        if not task:
            raise HTTPException(404, "任务不存在")

        root = Path(settings.root_path).resolve()
        targets = []
        for stored_path in (task.get("path"), task.get("archived_path")):
            if not stored_path:
                continue
            target = Path(stored_path).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                raise HTTPException(409, f"拒绝删除导入根目录外的文件：{target}")
            if target.exists() and not target.is_file():
                raise HTTPException(409, f"删除目标不是文件：{target}")
            if target not in targets:
                targets.append(target)

        # Keep the database transaction open until file deletion succeeds. If
        # the filesystem rejects deletion, closing the connection rolls back
        # all record deletions and leaves the task visible for another attempt.
        deleted_files = 0
        try:
            with repo.connection() as c:
                row = c.execute("SELECT file_id FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise HTTPException(404, "任务不存在")
                c.execute("DELETE FROM replay_samples WHERE task_id=?", (task_id,))
                for table in ("case_snapshots", "ai_runs", "review_issues", "task_images", "write_batches", "schema_snapshot_reads", "source_reports", "page_form_assignments", "examinations", "candidate_evidence", "cross_form_reviews", "ocr_versions"):
                    c.execute(f"DELETE FROM {table} WHERE task_id=?", (task_id,))
                c.execute("DELETE FROM events WHERE task_id=?", (task_id,))
                c.execute("DELETE FROM audits WHERE task_id=?", (task_id,))
                c.execute("DELETE FROM candidate_evidence WHERE task_id=?", (task_id,))
                c.execute("DELETE FROM field_candidates WHERE task_id=?", (task_id,))
                c.execute("DELETE FROM ocr_results WHERE task_id=?", (task_id,))
                c.execute("DELETE FROM tasks WHERE id=?", (task_id,))
                c.execute("DELETE FROM files WHERE id=?", (row["file_id"],))
                for target in targets:
                    try:
                        unlink_file(target)
                        deleted_files += 1
                    except FileNotFoundError:
                        pass
        except HTTPException:
            raise
        except OSError as exc:
            raise HTTPException(409, f"文件删除失败：{exc}") from exc

        return {"deleted": True, "task_id": task_id, "file_count": deleted_files}


def import_one(task_id: int, operator_id: str = "local", fields=None, attach=None, project=None):
    # Legacy confirm routes may only confirm an already validated proposal.
    # Arbitrary disease_data must never bypass the field catalog.
    if fields:
        raise HTTPException(422, "请通过问题处理接口指定 form_code、field_id 和 value")
    task = fetch_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task["status"] in {"succeeded", "succeeded_with_issues", "skipped"}:
        return task
    update_task(task_id, "queued", "queued")
    return fetch_task(task_id)


class ManualField(BaseModel):
    form_code: str
    field_id: str
    value: object


class ResolvePayload(BaseModel):
    action: str = "save"
    fields: list[ManualField] = Field(default_factory=list)
    operator_id: str = "local"
    form_code: str | None = None


class PageFormAssignmentPayload(BaseModel):
    page: int = Field(ge=1)
    form_code: str | None = None
    form_name: str | None = None
    form_category: str | None = None
    temporal_phase: str | None = None
    certainty: str = "determined"
    evidence: list[str] = Field(default_factory=list)
    operator_id: str = "local"


class OCRLayoutRetryPayload(BaseModel):
    page: int = Field(ge=1)
    region: dict = Field(default_factory=dict)


@app.post("/api/tasks/{task_id}/recheck")
def recheck_task(task_id: int):
    with task_lock(task_id):
        if not fetch_task(task_id):
            raise HTTPException(404, "任务不存在")
        try:
            get_pipeline().recheck(task_id)
            return fetch_task(task_id)
        except AdapterError as exc:
            raise HTTPException(409, str(exc))


@app.get("/api/tasks/{task_id}/issues")
def get_issues(task_id: int):
    task = fetch_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return task["issues"]


@app.get("/api/tasks/{task_id}/evidence")
def task_evidence(task_id: int):
    task = fetch_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return {"task_id": task_id, "source_reports": task.get("source_reports", []), "members": task.get("report_members", []), "ocr_versions": task.get("ocr_versions", []), "page_form_assignments": task.get("page_form_assignments", []), "examinations": task.get("examinations", []), "fields": task.get("fields", []), "issues": task.get("issues", [])}


@app.post("/api/tasks/{task_id}/page-form-assignment")
def update_page_form_assignment(task_id: int, payload: PageFormAssignmentPayload):
    task = fetch_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    snapshot = task.get("schema_snapshot")
    if not snapshot:
        raise HTTPException(409, "任务尚未读取 CRF")
    valid_forms = {field["form_code"] for field in normalize_fields(snapshot)}
    if payload.form_code is not None and payload.form_code not in valid_forms:
        raise HTTPException(422, "子表单不属于当前 CRF")
    if payload.certainty not in {"determined", "mixed", "unresolved"}:
        raise HTTPException(422, "certainty 必须是 determined、mixed 或 unresolved")
    assignment = payload.model_dump(exclude={"page", "operator_id"})
    repo.save_page_assignment(task_id, payload.page, assignment, snapshot_hash=snapshot.get("snapshot_hash"))
    with repo.connection() as c:
        c.execute("UPDATE field_candidates SET decision='invalidated' WHERE task_id=? AND source_page=? AND decision IN ('validated','unverified')", (task_id, payload.page))
        c.execute("UPDATE review_issues SET status='superseded',updated_at=? WHERE task_id=? AND source_page=? AND status='open'", (now(), task_id, payload.page))
    audit(task_id, "page_form_assignment.corrected", None, assignment, payload.operator_id)
    repo.save_event("page_form_assignment.corrected", {"page": payload.page, "form_code": payload.form_code, "operator_id": payload.operator_id}, task_id)
    return fetch_task(task_id)


@app.post("/api/tasks/{task_id}/ocr-layout-retry")
def retry_ocr_layout(task_id: int, payload: OCRLayoutRetryPayload):
    task = fetch_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    try:
        result = get_pipeline().retry_ocr_layout(task_id, task, payload.page, payload.region)
        return {"task_id": task_id, "result": result, "task": fetch_task(task_id)}
    except AdapterError as exc:
        raise HTTPException(409, str(exc))


@app.get("/api/tasks/{task_id}/policy")
def task_policy(task_id: int):
    task = fetch_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return {"task_id": task_id, "policy_snapshot": json.loads(task.get("policy_snapshot_json") or "{}"), "ai_runs": task.get("ai_runs", [])}


@app.post("/api/tasks/{task_id}/re-evaluate")
def re_evaluate(task_id: int):
    with task_lock(task_id):
        if not fetch_task(task_id):
            raise HTTPException(404, "任务不存在")
        try:
            get_pipeline().current_occurrences(task_id)
        except AdapterError as exc:
            raise HTTPException(409, str(exc))
        with repo.connection() as c:
            c.execute("UPDATE review_issues SET status='superseded',updated_at=? WHERE task_id=? AND status='open'", (now(), task_id))
        update_task(task_id, "queued", "queued", error_code=None, error_message=None, ai_status="queued")
        audit(task_id, "re-evaluate")
        return fetch_task(task_id)


@app.post("/api/tasks/{task_id}/issues/{issue_id}/resolve")
def resolve_issue(task_id: int, issue_id: int, payload: ResolvePayload):
    from .crf import field_index, validate_value
    with task_lock(task_id):
        task = fetch_task(task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        issue = next((x for x in task["issues"] if x["id"] == issue_id and x["status"] == "open"), None)
        if not issue:
            raise HTTPException(409, "问题不存在或已处理")
        pipeline = get_pipeline()
        try:
            if payload.action == "acknowledge":
                if not issue["payload"].get("resolved_by_rule"):
                    raise HTTPException(422, "此问题需要修正或重新判断，不能仅确认关闭")
            else:
                project = business.match_disease(task["disease_dir"])
                if not project or not task.get("case_id"):
                    raise HTTPException(409, "病例尚未匹配")
                latest = business.crf_snapshot(project)
                old = task.get("schema_snapshot")
                if not old or any(latest.get(k) != old.get(k) for k in ("snapshot_hash", "version_number", "form_id")):
                    raise HTTPException(409, "CRF 已更新或缺少快照，请重新判断")
                definitions = field_index(latest)
                if payload.action == "link_image":
                    code = payload.form_code
                    if code not in {x["form_code"] for x in definitions.values()}:
                        raise HTTPException(422, "子表单不属于当前 CRF")
                    page = issue["payload"].get("page")
                    targets = [x for x in task["images"] if page is None or x["page"] == page]
                    if not targets:
                        raise HTTPException(409, "没有成功上传的图片，请重新判断")
                    for image in targets:
                        if code not in image["form_codes"]:
                            business.link_image(task["case_id"], project, image["metadata"], [{"code": code, "name": next(" / ".join(x["form_path"][:-1]) for x in definitions.values() if x["form_code"] == code)}])
                        with repo.connection() as c:
                            c.execute("UPDATE task_images SET form_codes_json=?,status='linked' WHERE id=?", (json.dumps(sorted(set(image["form_codes"]) | {code})), image["id"]))
                    update_task(task_id, task["status"], task["stage"], image_status="linked")
                elif payload.action == "save":
                    if not payload.fields:
                        raise HTTPException(422, "至少指定一个待保存字段")
                    final, seen = [], set()
                    for item in payload.fields:
                        definition = definitions.get(item.field_id)
                        if not definition or definition["form_code"] != item.form_code or item.field_id in seen:
                            raise HTTPException(422, "字段 ID 或子表单不合法/重复")
                        seen.add(item.field_id)
                        value, error = validate_value(definition, item.value)
                        if error:
                            raise HTTPException(422, {"code": error, "field_id": item.field_id})
                        final.append({"field_id": item.field_id, "form_code": item.form_code, "final_value": value, "repeat_group": definition.get("repeat_group")})
                    if payload.operator_id == "auto":
                        raise HTTPException(422, "人工修正必须记录人工操作者")
                    for image in task["images"]:
                        forms = [{"code": code, "name": next(" / ".join(x["form_path"][:-1]) for x in definitions.values() if x["form_code"] == code)} for code in sorted({x["form_code"] for x in final} - set(image["form_codes"]))]
                        business.link_image(task["case_id"], project, image["metadata"], forms)
                        with repo.connection() as c:
                            c.execute("UPDATE task_images SET form_codes_json=?,status='linked' WHERE id=?", (json.dumps(sorted(set(image["form_codes"]) | {x["form_code"] for x in final})), image["id"]))
                    if not task["images"]:
                        raise HTTPException(409, "原图尚未上传，请先重新判断")
                    current = business.current_case(task["case_id"], project, strict=True)
                    pipeline.save_verified(task_id, project, latest, current, final, payload.operator_id)
                else:
                    raise HTTPException(422, "未知人工处理动作")
            resolution = payload.model_dump()
            with repo.connection() as c:
                c.execute("UPDATE review_issues SET status='resolved',resolution_json=?,resolved_by=?,resolved_at=?,updated_at=? WHERE id=? AND task_id=?", (json.dumps(resolution, ensure_ascii=False), payload.operator_id, now(), now(), issue_id, task_id))
            audit(task_id, "issue.resolved", issue["payload"], resolution, payload.operator_id)
            repo.save_event("issue.resolved", {"issue_id": issue_id}, task_id)
            pipeline.finish(task_id)
            return fetch_task(task_id)
        except (AdapterError, ValueError) as exc:
            pipeline.issue(task_id, getattr(exc, "code", "group_instance_invalid"), {"message": str(exc)}, severity="error")
            raise HTTPException(409, str(exc))


def confirm_one(task_id: int, payload: ConfirmPayload):
    return import_one(task_id, operator_id=payload.operator_id, fields=payload.fields or None, attach=payload.attach)


@app.post("/api/tasks/{task_id}/confirm")
def confirm_task(task_id: int, payload: ConfirmPayload = ConfirmPayload()):
    return confirm_one(task_id, payload)


class BatchPayload(BaseModel):
    task_ids: list[int]
    operator_id: str = "local"
    attach: bool | None = None


@app.post("/api/tasks/batch-confirm")
def batch_confirm(payload: BatchPayload):
    results, errors = [], []
    for task_id in payload.task_ids:
        try: results.append(confirm_one(task_id, ConfirmPayload(operator_id=payload.operator_id, attach=payload.attach)))
        except HTTPException as exc: errors.append({"task_id": task_id, "error": exc.detail})
    return {"succeeded": results, "errors": errors}


@app.post("/api/tasks/{task_id}/retry")
def retry_task(task_id: int):
    return queue_task_retry(task_id, "full", "retry")


def queue_task_retry(task_id: int, mode: str, audit_action: str):
    with task_lock(task_id):
        task = fetch_task(task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        update_task(task_id, "queued", "queued", processing_mode=mode, error_code=None, error_message=None, attempt_count=task["attempt_count"] + 1)
        audit(task_id, audit_action)
        return fetch_task(task_id)


@app.post("/api/tasks/{task_id}/retry-ocr")
def retry_ocr_task(task_id: int):
    return queue_task_retry(task_id, "ocr", "retry_ocr")


@app.post("/api/tasks/{task_id}/retry-matching")
def retry_matching_task(task_id: int):
    return queue_task_retry(task_id, "matching", "retry_matching")


@app.post("/api/tasks/{task_id}/retry-write")
def retry_write_task(task_id: int):
    return queue_task_retry(task_id, "write", "retry_write")


@app.post("/api/tasks/{task_id}/skip")
def skip_task(task_id: int):
    if not fetch_task(task_id): raise HTTPException(404, "任务不存在")
    update_task(task_id, "skipped", "skipped")
    audit(task_id, "skip")
    return fetch_task(task_id)


@app.post("/api/tasks/{task_id}/replay")
def replay_task(task_id: int):
    task = fetch_task(task_id)
    if not task: raise HTTPException(404, "任务不存在")
    with repo.connection() as c:
        c.execute("INSERT INTO replay_samples(task_id,payload_json,created_at) VALUES(?,?,?)", (task_id, json.dumps(task, ensure_ascii=False), now()))
    update_task(task_id, "queued", "queued", error_code=None, error_message=None)
    audit(task_id, "replay")
    return {"task_id": task_id, "replayed": True}


@app.get("/api/templates")
def templates(disease_name: str | None = None):
    with repo.connection() as c:
        rows = c.execute("SELECT * FROM templates" + (" WHERE disease_name=?" if disease_name else "") + " ORDER BY updated_at DESC", ((disease_name,) if disease_name else ())).fetchall()
    return [dict(x) | {"schema": json.loads(x["schema_json"])} for x in rows]


@app.put("/api/templates/{disease_name}/{version}")
def put_template(disease_name: str, version: str, payload: dict):
    schema = payload.get("schema", payload)
    with repo.connection() as c:
        c.execute("INSERT INTO templates(disease_name,disease_id,version,schema_json,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(disease_name,version) DO UPDATE SET schema_json=excluded.schema_json,updated_at=excluded.updated_at", (disease_name, payload.get("disease_id"), version, json.dumps(schema, ensure_ascii=False), now()))
    return {"disease_name": disease_name, "version": version, "schema": schema}


@app.put("/api/mappings/{disease_name}")
def put_mapping(disease_name: str, payload: dict[str, str]):
    with repo.connection() as c:
        for source_key, field_id in payload.items():
            c.execute("INSERT INTO mappings(disease_name,source_key,field_id,updated_at) VALUES(?,?,?,?) ON CONFLICT(disease_name,source_key) DO UPDATE SET field_id=excluded.field_id,updated_at=excluded.updated_at", (disease_name, source_key, field_id, now()))
    return payload


@app.get("/api/mappings/{disease_name}")
def get_mapping(disease_name: str):
    with repo.connection() as c:
        rows = c.execute("SELECT source_key,field_id FROM mappings WHERE disease_name=?", (disease_name,)).fetchall()
    return {x["source_key"]: x["field_id"] for x in rows}


@app.get("/api/events")
async def events(after: int = 0):
    async def stream():
        cursor = after
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        subscribers.add(queue)
        try:
            while True:
                for event in repo.get_events(cursor):
                    cursor = event["id"]
                    yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally: subscribers.discard(queue)
    return StreamingResponse(stream(), media_type="text/event-stream")


@app.websocket("/api/events/ws")
async def websocket_events(websocket: WebSocket):
    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    subscribers.add(queue)
    try:
        while True:
            await websocket.send_json(await queue.get())
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally: subscribers.discard(queue)


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(Path(__file__).parent.parent / "web" / "index.html")

