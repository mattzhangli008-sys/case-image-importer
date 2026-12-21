import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Settings
from app.db import Repository
from app.scanner import Scanner


class ScannerTests(unittest.TestCase):
    def test_numbered_page_screenshots_create_one_document_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "inbox"
            patient = root / "胃癌" / "patient-001"
            patient.mkdir(parents=True)
            for page in range(1, 4):
                (patient / f"page-{page:03}.png").write_bytes(f"page {page}".encode())

            repo = Repository(str(Path(directory) / "importer.sqlite3"))
            scanner = Scanner(repo, Settings(root_path=str(root), stability_seconds=0))
            result = scanner.scan()

            self.assertEqual(result["discovered"], 3)
            self.assertEqual(result["created"], 1)
            with repo.connection() as connection:
                rows = connection.execute("SELECT f.name,t.status FROM tasks t JOIN files f ON f.id=t.file_id ORDER BY f.name").fetchall()
            self.assertEqual([(row["name"], row["status"]) for row in rows], [("page-001.png", "discovered")])

    def test_discovers_files_in_nested_patient_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "inbox"
            nested = root / "胃癌" / "patient-001" / "胃镜" / "2026"
            nested.mkdir(parents=True)
            source = nested / "report.jpg"
            source.write_bytes(b"image")
            (nested / "notes.txt").write_text("ignored", encoding="utf-8")

            repo = Repository(str(Path(directory) / "importer.sqlite3"))
            scanner = Scanner(repo, Settings(root_path=str(root), stability_seconds=0))
            result = scanner.scan()

            self.assertEqual(result["discovered"], 2)
            self.assertEqual(result["created"], 1)
            with repo.connection() as connection:
                file_row = connection.execute("SELECT * FROM files").fetchone()
                task_count = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            self.assertEqual(file_row["path"], str(source.resolve()))
            self.assertEqual(file_row["disease_dir"], "胃癌")
            self.assertEqual(file_row["patient_no"], "patient-001")
            self.assertEqual(task_count, 1)

    def test_repeated_scan_does_not_refresh_existing_task_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "inbox"
            patient = root / "胃癌" / "patient-001"
            patient.mkdir(parents=True)
            source = patient / "report.jpg"
            source.write_bytes(b"image")

            repo = Repository(str(Path(directory) / "importer.sqlite3"))
            scanner = Scanner(repo, Settings(root_path=str(root), stability_seconds=0))
            scanner.scan()
            original_timestamp = "2020-01-01T00:00:00+00:00"
            with repo.connection() as connection:
                connection.execute("UPDATE tasks SET status='succeeded',updated_at=?", (original_timestamp,))

            scanner.scan()

            with repo.connection() as connection:
                timestamp = connection.execute("SELECT updated_at FROM tasks").fetchone()[0]
            self.assertEqual(timestamp, original_timestamp)


if __name__ == "__main__":
    unittest.main()


def test_same_folder_arbitrary_images_freeze_as_one_report():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "inbox"
        patient = root / "胃癌" / "patient-002" / "batch"
        patient.mkdir(parents=True)
        names = ["lab.jpg", "scope-photo.png", "unknown-name.webp"]
        for index, name in enumerate(names):
            (patient / name).write_bytes(f"image-{index}".encode())
        repo = Repository(str(Path(directory) / "importer.sqlite3"))
        scanner = Scanner(repo, Settings(root_path=str(root), stability_seconds=0))
        result = scanner.scan()
        assert result["created"] == 1
        with repo.connection() as connection:
            tasks = connection.execute("SELECT id FROM tasks").fetchall()
            members = connection.execute("SELECT f.name,m.page FROM report_members m JOIN files f ON f.id=m.file_id ORDER BY m.page").fetchall()
        assert len(tasks) == 1
        assert [(row["name"], row["page"]) for row in members] == list(zip(sorted(names), [1, 2, 3]))
        from app.pipeline import Pipeline
        pipeline = Pipeline(repo, Settings(root_path=str(root), stability_seconds=0), None, None, None, None)
        task = pipeline.task(tasks[0]["id"])
        assert [Path(path).name for path in task["member_paths"]] == sorted(names)
        assert scanner.scan()["created"] == 0
        (patient / "late-b.jpg").write_bytes(b"late-b")
        (patient / "late-a.jpg").write_bytes(b"late-a")
        assert scanner.scan()["created"] == 1
        with repo.connection() as connection:
            grouped = connection.execute("SELECT count(*) FROM report_members").fetchone()[0]
        assert grouped == 5
