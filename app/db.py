from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Repository:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.init()

    @contextmanager
    def connection(self):
        with self.lock:
            con = sqlite3.connect(self.path, timeout=30)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA journal_mode=WAL")
            try:
                yield con
                con.commit()
            finally:
                con.close()

    def init(self):
        with self.connection() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, disease_dir TEXT NOT NULL, patient_no TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, sha256 TEXT, mime TEXT, stable_count INTEGER NOT NULL DEFAULT 0, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, archived_path TEXT);
            CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL UNIQUE REFERENCES files(id), status TEXT NOT NULL, stage TEXT NOT NULL, attempt_count INTEGER NOT NULL DEFAULT 0, disease_id TEXT, patient_id TEXT, case_id TEXT, idempotency_key TEXT NOT NULL UNIQUE, error_code TEXT, error_message TEXT, document_type TEXT, confidence REAL, schema_version TEXT, attachment_id TEXT, attachment_url TEXT, attachment_file_name TEXT, attachment_file_type TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS report_members (task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, file_id INTEGER NOT NULL UNIQUE REFERENCES files(id), page INTEGER NOT NULL, PRIMARY KEY(task_id,page));
            CREATE TABLE IF NOT EXISTS ocr_results (task_id INTEGER PRIMARY KEY REFERENCES tasks(id), model TEXT, text TEXT, pages_json TEXT, elapsed_ms INTEGER, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS field_candidates (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), field_id TEXT NOT NULL, field_label TEXT, raw_value TEXT, normalized_value TEXT, confidence REAL, source_page INTEGER, source_text TEXT, decision TEXT NOT NULL DEFAULT 'pending', UNIQUE(task_id, field_id));
            CREATE TABLE IF NOT EXISTS audits (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), operator_id TEXT, action TEXT NOT NULL, old_value_json TEXT, new_value_json TEXT, request_id TEXT, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS templates (id INTEGER PRIMARY KEY, disease_name TEXT NOT NULL, disease_id TEXT, version TEXT NOT NULL, schema_json TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(disease_name, version));
            CREATE TABLE IF NOT EXISTS mappings (id INTEGER PRIMARY KEY, disease_name TEXT NOT NULL, source_key TEXT NOT NULL, field_id TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(disease_name, source_key));
            CREATE TABLE IF NOT EXISTS replay_samples (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL, replayed_at TEXT);
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, task_id INTEGER, kind TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS schema_snapshots (id INTEGER PRIMARY KEY, disease_code TEXT NOT NULL, version_number TEXT NOT NULL, form_id TEXT, schema_hash TEXT NOT NULL, template_hash TEXT NOT NULL, dict_hash TEXT NOT NULL, snapshot_hash TEXT NOT NULL, payload_json TEXT NOT NULL, fetched_at TEXT NOT NULL, UNIQUE(disease_code,snapshot_hash));
            CREATE TABLE IF NOT EXISTS case_snapshots (task_id INTEGER PRIMARY KEY REFERENCES tasks(id), case_id TEXT NOT NULL, version_at_read TEXT, values_json TEXT NOT NULL, forms_json TEXT, read_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS ai_runs (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), phase TEXT NOT NULL, round_no INTEGER NOT NULL, provider TEXT, model TEXT, prompt_version TEXT NOT NULL, input_json TEXT NOT NULL, output_json TEXT, status TEXT NOT NULL, error_json TEXT, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS review_issues (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), issue_code TEXT NOT NULL, severity TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', form_code TEXT, field_id TEXT, source_page INTEGER, payload_json TEXT NOT NULL, resolution_json TEXT, resolved_by TEXT, resolved_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_review_issues_task ON review_issues(task_id,status);
            CREATE TABLE IF NOT EXISTS task_images (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), page INTEGER NOT NULL, metadata_json TEXT NOT NULL, form_codes_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL, UNIQUE(task_id,page));
            CREATE TABLE IF NOT EXISTS schema_snapshot_reads (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), payload_json TEXT NOT NULL, read_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS write_batches (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), payload_json TEXT NOT NULL, occurrences_json TEXT NOT NULL, status TEXT NOT NULL, actual_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            -- Durable evidence graph used by the staged importer. These tables
            -- are additive so existing task history remains readable.
            CREATE TABLE IF NOT EXISTS source_reports (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, directory_path TEXT NOT NULL, freeze_hash TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'frozen', predecessor_id INTEGER REFERENCES source_reports(id), created_at TEXT NOT NULL, UNIQUE(task_id));
            CREATE TABLE IF NOT EXISTS page_form_assignments (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, image_id INTEGER, page INTEGER NOT NULL, form_code TEXT, form_name TEXT, form_category TEXT, temporal_phase TEXT, certainty TEXT NOT NULL DEFAULT 'unresolved', evidence_json TEXT NOT NULL DEFAULT '{}', crf_snapshot_hash TEXT, version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(task_id,page,version));
            CREATE TABLE IF NOT EXISTS examinations (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, form_code TEXT, repeat_group TEXT, examination_key TEXT, report_no TEXT, examination_time TEXT, specimen_no TEXT, temporal_phase TEXT, status TEXT NOT NULL DEFAULT 'unresolved', evidence_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(task_id,examination_key));
            CREATE TABLE IF NOT EXISTS candidate_evidence (id INTEGER PRIMARY KEY, candidate_id INTEGER REFERENCES field_candidates(id) ON DELETE CASCADE, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, image_id INTEGER, cell_id TEXT, source_form_code TEXT, examination_id INTEGER REFERENCES examinations(id), raw_text TEXT, normalized_value_json TEXT, rejection_code TEXT, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cross_form_reviews (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, field_id TEXT NOT NULL, examination_id INTEGER, candidate_ids_json TEXT NOT NULL, input_json TEXT NOT NULL, output_json TEXT, decision TEXT NOT NULL, policy_version TEXT, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS ocr_versions (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, image_id INTEGER, page INTEGER, provider TEXT, model TEXT, version INTEGER NOT NULL DEFAULT 1, input_fingerprint TEXT, output_json TEXT NOT NULL, quality_status TEXT NOT NULL DEFAULT 'unreviewed', created_at TEXT NOT NULL, UNIQUE(task_id,page,version));
            CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
            CREATE INDEX IF NOT EXISTS idx_events_id ON events(id);
            """)
            # Keep databases created before newer task metadata was introduced usable.
            columns = {row[1] for row in c.execute("PRAGMA table_info(field_candidates)").fetchall()}
            if "field_label" not in columns:
                c.execute("ALTER TABLE field_candidates ADD COLUMN field_label TEXT")
            task_columns = {row[1] for row in c.execute("PRAGMA table_info(tasks)").fetchall()}
            if "imported_field_count" not in task_columns:
                c.execute("ALTER TABLE tasks ADD COLUMN imported_field_count INTEGER NOT NULL DEFAULT 0")
                # Backfill the count for successful tasks created before this
                # column existed from their success audit payload.
                legacy_tasks = c.execute("SELECT id FROM tasks WHERE status='succeeded' AND imported_field_count=0").fetchall()
                for task in legacy_tasks:
                    audit = c.execute("SELECT new_value_json FROM audits WHERE task_id=? AND action='succeeded' ORDER BY id DESC LIMIT 1", (task[0],)).fetchone()
                    if not audit:
                        continue
                    try:
                        values = json.loads(audit[0] or "{}")
                    except (TypeError, ValueError):
                        values = {}
                    if isinstance(values, dict) and values:
                        c.execute("UPDATE tasks SET imported_field_count=? WHERE id=?", (len(values), task[0]))
            for column in ("attachment_url", "attachment_file_name", "attachment_file_type"):
                if column not in task_columns:
                    c.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT")
            task_columns = {row[1] for row in c.execute("PRAGMA table_info(tasks)").fetchall()}
            for column, definition in (("schema_snapshot_id", "INTEGER"), ("schema_hash", "TEXT"), ("case_snapshot_at", "TEXT"), ("image_status", "TEXT"), ("ai_status", "TEXT"), ("write_status", "TEXT"), ("verify_status", "TEXT"), ("processing_mode", "TEXT NOT NULL DEFAULT 'full'")):
                if column not in task_columns:
                    c.execute(f"ALTER TABLE tasks ADD COLUMN {column} {definition}")
            task_columns = {row[1] for row in c.execute("PRAGMA table_info(tasks)").fetchall()}
            if "report_groups_json" not in task_columns:
                c.execute("ALTER TABLE tasks ADD COLUMN report_groups_json TEXT")
            if "matching_started_at" not in task_columns:
                c.execute("ALTER TABLE tasks ADD COLUMN matching_started_at TEXT")
            candidate_columns = {row[1] for row in c.execute("PRAGMA table_info(field_candidates)").fetchall()}
            for column, definition in (("form_code", "TEXT"), ("proposal_json", "TEXT"), ("final_value_json", "TEXT"), ("actual_value_json", "TEXT")):
                if column not in candidate_columns:
                    c.execute(f"ALTER TABLE field_candidates ADD COLUMN {column} {definition}")
            if "report_id" not in candidate_columns:
                c.execute("ALTER TABLE field_candidates ADD COLUMN report_id TEXT NOT NULL DEFAULT ''")
                # One field can occur in several independent reports. Keep
                # each candidate so retries do not silently lose earlier rows.
                for row in c.execute("SELECT id,proposal_json FROM field_candidates WHERE proposal_json IS NOT NULL").fetchall():
                    try:
                        report_id = json.loads(row["proposal_json"]).get("report_id") or ""
                    except (TypeError, ValueError, AttributeError):
                        report_id = ""
                    c.execute("UPDATE field_candidates SET report_id=? WHERE id=?", (report_id, row["id"]))
            table_sql = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='field_candidates'").fetchone()[0]
            updated_sql = re.sub(r"UNIQUE\s*\(\s*task_id\s*,\s*field_id\s*\)", "UNIQUE(task_id, field_id, report_id)", table_sql, flags=re.I)
            if updated_sql != table_sql:
                updated_sql = updated_sql.replace("field_candidates", "field_candidates_by_report", 1)
                c.execute(updated_sql)
                c.execute("INSERT INTO field_candidates_by_report SELECT * FROM field_candidates")
                c.execute("DROP TABLE field_candidates")
                c.execute("ALTER TABLE field_candidates_by_report RENAME TO field_candidates")
            write_columns = {row[1] for row in c.execute("PRAGMA table_info(write_batches)")}
            if "candidates_json" not in write_columns:
                c.execute("ALTER TABLE write_batches ADD COLUMN candidates_json TEXT NOT NULL DEFAULT '[]'")
            if "case_status_before" not in write_columns:
                c.execute("ALTER TABLE write_batches ADD COLUMN case_status_before TEXT")
            if "old_values_json" not in write_columns:
                c.execute("ALTER TABLE write_batches ADD COLUMN old_values_json TEXT NOT NULL DEFAULT '{}'")
            ai_columns = {row[1] for row in c.execute("PRAGMA table_info(ai_runs)")}
            for column, definition in (("policy_version", "TEXT"), ("stage_profile_json", "TEXT"), ("request_json", "TEXT"), ("usage_json", "TEXT"), ("elapsed_ms", "INTEGER"), ("finish_reason", "TEXT"), ("endpoint_version", "TEXT"), ("cache_status", "TEXT")):
                if column not in ai_columns:
                    c.execute(f"ALTER TABLE ai_runs ADD COLUMN {column} {definition}")
            task_columns = {row[1] for row in c.execute("PRAGMA table_info(tasks)")}
            if "policy_snapshot_json" not in task_columns:
                c.execute("ALTER TABLE tasks ADD COLUMN policy_snapshot_json TEXT")
            ocr_columns = {row[1] for row in c.execute("PRAGMA table_info(ocr_results)")}
            for column, definition in (("structured_json", "TEXT"), ("input_fingerprint", "TEXT"), ("ocr_version", "INTEGER NOT NULL DEFAULT 1"), ("quality_status", "TEXT NOT NULL DEFAULT 'unreviewed'")):
                if column not in ocr_columns:
                    c.execute(f"ALTER TABLE ocr_results ADD COLUMN {column} {definition}")

    @staticmethod
    def row(row):
        return dict(row) if row else None

    def save_event(self, kind: str, payload: dict, task_id: int | None = None):
        with self.connection() as c:
            cur = c.execute("INSERT INTO events(task_id,kind,payload_json,created_at) VALUES(?,?,?,?)", (task_id, kind, json.dumps(payload, ensure_ascii=False), now()))
            return cur.lastrowid

    def get_events(self, after: int = 0, limit: int = 100):
        with self.connection() as c:
            rows = c.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after, limit)).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]

    def load_settings(self):
        with self.connection() as c:
            row = c.execute("SELECT payload FROM settings WHERE id=1").fetchone()
            return json.loads(row["payload"]) if row else None

    def save_settings(self, payload: dict):
        with self.connection() as c:
            c.execute("INSERT INTO settings(id,payload,updated_at) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at", (json.dumps(payload, ensure_ascii=False), now()))

    def freeze_source_report(self, task_id: int, directory_path: str, members: list[dict], freeze_hash: str, predecessor_id: int | None = None):
        """Persist the pre-OCR directory freeze and its immutable member list."""
        with self.connection() as c:
            c.execute("INSERT INTO source_reports(task_id,directory_path,freeze_hash,predecessor_id,created_at) VALUES(?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET directory_path=excluded.directory_path,freeze_hash=excluded.freeze_hash", (task_id, directory_path, freeze_hash, predecessor_id, now()))
            report_id = c.execute("SELECT id FROM source_reports WHERE task_id=?", (task_id,)).fetchone()[0]
            for member in members:
                c.execute("INSERT OR IGNORE INTO report_members(task_id,file_id,page) VALUES(?,?,?)", (task_id, member["file_id"], member["page"]))
            return report_id

    def save_page_assignment(self, task_id: int, page: int, assignment: dict, *, image_id: int | None = None, snapshot_hash: str | None = None):
        with self.connection() as c:
            previous = c.execute("SELECT COALESCE(MAX(version),0) FROM page_form_assignments WHERE task_id=? AND page=?", (task_id, page)).fetchone()[0]
            version = int(previous) + 1
            c.execute("INSERT INTO page_form_assignments(task_id,image_id,page,form_code,form_name,form_category,temporal_phase,certainty,evidence_json,crf_snapshot_hash,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (task_id, image_id, page, assignment.get("form_code"), assignment.get("form_name"), assignment.get("form_category"), assignment.get("temporal_phase"), assignment.get("certainty", "unresolved"), json.dumps(assignment.get("evidence", {}), ensure_ascii=False), snapshot_hash, version, now(), now()))
            return c.execute("SELECT last_insert_rowid()").fetchone()[0]

    def save_examination(self, task_id: int, examination: dict):
        key = examination.get("examination_key") or json.dumps({k: examination.get(k) for k in ("form_code", "report_no", "examination_time", "specimen_no", "temporal_phase")}, ensure_ascii=False, sort_keys=True)
        with self.connection() as c:
            c.execute("INSERT INTO examinations(task_id,form_code,repeat_group,examination_key,report_no,examination_time,specimen_no,temporal_phase,status,evidence_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id,examination_key) DO UPDATE SET status=excluded.status,evidence_json=excluded.evidence_json,updated_at=excluded.updated_at", (task_id, examination.get("form_code"), examination.get("repeat_group"), key, examination.get("report_no"), examination.get("examination_time"), examination.get("specimen_no"), examination.get("temporal_phase"), examination.get("status", "unresolved"), json.dumps(examination.get("evidence", {}), ensure_ascii=False), now(), now()))
            return c.execute("SELECT id FROM examinations WHERE task_id=? AND examination_key=?", (task_id, key)).fetchone()[0]

    def save_cross_form_review(self, task_id: int, field_id: str, candidate_ids: list[int], input_payload: dict, output_payload: dict | None, decision: str, policy_version: str):
        with self.connection() as c:
            cur = c.execute("INSERT INTO cross_form_reviews(task_id,field_id,candidate_ids_json,input_json,output_json,decision,policy_version,created_at) VALUES(?,?,?,?,?,?,?,?)", (task_id, field_id, json.dumps(candidate_ids), json.dumps(input_payload, ensure_ascii=False), json.dumps(output_payload, ensure_ascii=False) if output_payload is not None else None, decision, policy_version, now()))
            return cur.lastrowid

    def save_ocr_version(self, task_id: int, page: int, payload: dict, *, provider: str | None = None, model: str | None = None, input_fingerprint: str | None = None, quality_status: str = "unreviewed"):
        with self.connection() as c:
            previous = c.execute("SELECT COALESCE(MAX(version),0) FROM ocr_versions WHERE task_id=? AND page=?", (task_id, page)).fetchone()[0]
            version = int(previous) + 1
            cur = c.execute("INSERT INTO ocr_versions(task_id,page,provider,model,version,input_fingerprint,output_json,quality_status,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (task_id, page, provider, model, version, input_fingerprint, json.dumps(payload, ensure_ascii=False), quality_status, now()))
            return cur.lastrowid, version

