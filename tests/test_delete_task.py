import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import main
from app.config import Settings
from app.db import Repository, now


def create_task(repo: Repository, source: Path, archived_path: Path | None = None) -> int:
    timestamp = now()
    with repo.connection() as connection:
        cursor = connection.execute(
            """INSERT INTO files(path,disease_dir,patient_no,name,size,mtime_ns,sha256,mime,stable_count,first_seen_at,last_seen_at,archived_path)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (str(source), "胃癌", "patient-001", source.name, 5, 1, "hash", "image/jpeg", 2, timestamp, timestamp, str(archived_path) if archived_path else None),
        )
        file_id = cursor.lastrowid
        cursor = connection.execute(
            "INSERT INTO tasks(file_id,status,stage,idempotency_key,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (file_id, "succeeded", "succeeded", f"key-{file_id}", timestamp, timestamp),
        )
        task_id = cursor.lastrowid
        connection.execute("INSERT INTO ocr_results(task_id,text,created_at) VALUES(?,?,?)", (task_id, "ocr", timestamp))
        connection.execute("INSERT INTO field_candidates(task_id,field_id,decision) VALUES(?,?,?)", (task_id, "field", "pending"))
        connection.execute("INSERT INTO audits(task_id,action,created_at) VALUES(?,?,?)", (task_id, "test", timestamp))
        connection.execute("INSERT INTO replay_samples(task_id,payload_json,created_at) VALUES(?,?,?)", (task_id, "{}", timestamp))
        connection.execute("INSERT INTO events(task_id,kind,payload_json,created_at) VALUES(?,?,?,?)", (task_id, "test", "{}", timestamp))
    return task_id


class DeleteTaskTests(unittest.TestCase):
    def test_deletes_file_and_all_task_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "inbox"
            source = root / "胃癌" / "patient-001" / "report.jpg"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"image")
            repo = Repository(str(Path(directory) / "importer.sqlite3"))
            task_id = create_task(repo, source)

            with patch.object(main, "repo", repo), patch.object(main.settings, "root_path", str(root)):
                result = main.delete_task(task_id)

            self.assertTrue(result["deleted"])
            self.assertFalse(source.exists())
            with repo.connection() as connection:
                for table in ("files", "tasks", "ocr_results", "field_candidates", "audits", "replay_samples", "events", "case_snapshots", "ai_runs", "review_issues", "task_images", "write_batches", "schema_snapshot_reads"):
                    self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)

    def test_deletes_archived_file_when_source_was_moved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "inbox"
            source = root / "胃癌" / "patient-001" / "report.jpg"
            archived = root / "_processed" / "report.jpg"
            archived.parent.mkdir(parents=True)
            archived.write_bytes(b"image")
            repo = Repository(str(Path(directory) / "importer.sqlite3"))
            task_id = create_task(repo, source, archived)

            with patch.object(main, "repo", repo), patch.object(main.settings, "root_path", str(root)):
                main.delete_task(task_id)

            self.assertFalse(archived.exists())

    def test_retries_after_readonly_permission_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "inbox"
            source = root / "胃癌" / "patient-001" / "readonly.pdf"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"pdf")
            repo = Repository(str(Path(directory) / "importer.sqlite3"))
            task_id = create_task(repo, source)

            real_unlink = Path.unlink
            calls = 0

            def unlink_with_first_permission_error(path):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise PermissionError(5, "Access is denied", str(path))
                return real_unlink(path)

            with patch.object(main, "repo", repo), patch.object(main.settings, "root_path", str(root)), \
                    patch.object(Path, "unlink", unlink_with_first_permission_error), \
                    patch.object(Path, "chmod") as chmod:
                result = main.delete_task(task_id)

            self.assertTrue(result["deleted"])
            self.assertFalse(source.exists())
            chmod.assert_called_once()
            self.assertEqual(calls, 2)

    def test_rejects_file_outside_import_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "inbox"
            outside = Path(directory) / "outside.jpg"
            root.mkdir()
            outside.write_bytes(b"image")
            repo = Repository(str(Path(directory) / "importer.sqlite3"))
            task_id = create_task(repo, outside)

            with patch.object(main, "repo", repo), patch.object(main.settings, "root_path", str(root)):
                with self.assertRaises(HTTPException) as raised:
                    main.delete_task(task_id)

            self.assertEqual(raised.exception.status_code, 409)
            self.assertTrue(outside.exists())
            with repo.connection() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
