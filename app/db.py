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
            CREATE TABLE IF NOT EXISTS ocr_results (task_id INTEGER PRIMARY KEY REFERENCES tasks(id), model TEXT, text TEXT, pages_json TEXT, elapsed_ms INTEGER, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS field_candidates (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), field_id TEXT NOT NULL, field_label TEXT, raw_value TEXT, normalized_value TEXT, confidence REAL, source_page INTEGER, source_text TEXT, decision TEXT NOT NULL DEFAULT 'pending', UNIQUE(task_id, field_id));
            CREATE TABLE IF NOT EXISTS candidate_assessments (
                id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
                round_no INTEGER NOT NULL, schema_version TEXT NOT NULL, schema_hash TEXT NOT NULL,
                disposition TEXT NOT NULL, candidate_json TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_candidate_round ON candidate_assessments(task_id,round_no);
            CREATE TABLE IF NOT EXISTS audits (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), operator_id TEXT, action TEXT NOT NULL, old_value_json TEXT, new_value_json TEXT, request_id TEXT, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS templates (id INTEGER PRIMARY KEY, disease_name TEXT NOT NULL, disease_id TEXT, version TEXT NOT NULL, schema_json TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(disease_name, version));
            CREATE TABLE IF NOT EXISTS mappings (id INTEGER PRIMARY KEY, disease_name TEXT NOT NULL, source_key TEXT NOT NULL, field_id TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(disease_name, source_key));
            CREATE TABLE IF NOT EXISTS saved_proposals (task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
                input_hash TEXT NOT NULL, proposals_json TEXT NOT NULL);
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
            if "occurrence_id" not in candidate_columns:
                c.execute("ALTER TABLE field_candidates ADD COLUMN occurrence_id TEXT NOT NULL DEFAULT ''")
            table_sql = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='field_candidates'").fetchone()[0]
            updated_sql = re.sub(r"UNIQUE\s*\(\s*task_id\s*,\s*field_id\s*(?:,\s*report_id\s*)?\)", "UNIQUE(task_id, field_id, report_id, occurrence_id)", table_sql, flags=re.I)
            if updated_sql != table_sql:
                updated_sql = updated_sql.replace("field_candidates", "field_candidates_by_instance", 1)
                c.execute(updated_sql)
                c.execute("INSERT INTO field_candidates_by_instance SELECT * FROM field_candidates")
                c.execute("DROP TABLE field_candidates")
                c.execute("ALTER TABLE field_candidates_by_instance RENAME TO field_candidates")
            write_columns = {row[1] for row in c.execute("PRAGMA table_info(write_batches)")}
            if "candidates_json" not in write_columns:
                c.execute("ALTER TABLE write_batches ADD COLUMN candidates_json TEXT NOT NULL DEFAULT '[]'")
            if "case_status_before" not in write_columns:
                c.execute("ALTER TABLE write_batches ADD COLUMN case_status_before TEXT")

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

