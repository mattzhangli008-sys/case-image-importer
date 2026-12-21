from __future__ import annotations

import hashlib
import mimetypes
import os
from pathlib import Path

from .db import Repository, now
from .page_images import numbered_page_groups

SUPPORTED = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".pdf"}


class Scanner:
    def __init__(self, repo: Repository, settings):
        self.repo, self.settings = repo, settings

    def _hash(self, path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def scan(self, full: bool = True) -> dict:
        root = Path(self.settings.root_path).resolve()
        root.mkdir(parents=True, exist_ok=True)
        discovered = skipped = unstable = created = 0
        empty_dirs = []
        seen_paths = set()
        with self.repo.connection() as c:
            for disease in sorted(root.iterdir()):
                if not disease.is_dir() or disease.name.startswith(".") or disease.name == self.settings.archive_dir:
                    continue
                patient_dirs = [p for p in disease.iterdir() if p.is_dir() and not p.name.startswith(".")]
                if not patient_dirs:
                    # Emit after the write transaction; SQLite does not allow a
                    # second writer while the scan transaction is open.
                    empty_dirs.append(str(disease))
                for patient in sorted(patient_dirs):
                    # A patient may group source files in nested folders. Keep
                    # the first-level directory as the patient identity while
                    # recursively discovering files below it.
                    patient_files = sorted(patient.rglob("*"))
                    page_group_children = {}
                    page_group_members = {}
                    pending_report_members = []
                    image_suffixes = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
                    directories = {path.parent for path in patient_files if path.is_file()}
                    for directory in directories:
                        images = tuple(sorted(path for path in directory.iterdir()
                                              if path.is_file() and path.suffix.lower() in image_suffixes
                                              and not path.name.startswith(".")))
                        unassigned = tuple(path for path in images if not c.execute(
                            "SELECT 1 FROM files f LEFT JOIN tasks t ON t.file_id=f.id LEFT JOIN report_members m ON m.file_id=f.id WHERE f.path=? AND (t.id IS NOT NULL OR m.file_id IS NOT NULL)",
                            (str(path),),
                        ).fetchone())
                        if len(unassigned) > 1:
                            page_group_members[unassigned[0]] = unassigned
                            page_group_children.update({path: unassigned[0] for path in unassigned[1:]})
                    for directory in {path.parent for path in patient_files if path.is_file()}:
                        for group in numbered_page_groups(directory):
                            # Existing per-page task histories must remain
                            # independent; silently folding them could skip an
                            # unprocessed page behind an already completed anchor.
                            if any(c.execute("SELECT 1 FROM tasks t JOIN files f ON f.id=t.file_id WHERE f.path=?", (str(path),)).fetchone() for path in group[1:]):
                                continue
                            anchor = group[0]
                            page_group_children.update({path: anchor for path in group[1:]})
                            page_group_members.setdefault(anchor, group)
                    for path in patient_files:
                        relative_parts = path.relative_to(patient).parts
                        if not path.is_file() or any(part.startswith(".") for part in relative_parts):
                            continue
                        discovered += 1
                        seen_paths.add(str(path))
                        suffix = path.suffix.lower()
                        stat = path.stat()
                        if suffix not in SUPPORTED:
                            skipped += 1
                            continue
                        existing = c.execute("SELECT * FROM files WHERE path=?", (str(path),)).fetchone()
                        stable_count = (existing["stable_count"] + 1) if existing and existing["size"] == stat.st_size and existing["mtime_ns"] == stat.st_mtime_ns else 1
                        sha = existing["sha256"] if existing and stable_count < 2 else self._hash(path)
                        c.execute("""INSERT INTO files(path,disease_dir,patient_no,name,size,mtime_ns,sha256,mime,stable_count,first_seen_at,last_seen_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,sha256=COALESCE(excluded.sha256,files.sha256),mime=excluded.mime,stable_count=excluded.stable_count,last_seen_at=excluded.last_seen_at""",
                            (str(path), disease.name, patient.name, path.name, stat.st_size, stat.st_mtime_ns, sha, mimetypes.guess_type(path.name)[0] or "application/octet-stream", stable_count, existing["first_seen_at"] if existing else now(), now()))
                        file_row = c.execute("SELECT * FROM files WHERE path=?", (str(path),)).fetchone()
                        if c.execute("SELECT 1 FROM report_members WHERE file_id=?", (file_row["id"],)).fetchone():
                            continue
                        anchor = page_group_children.get(path)
                        if anchor is not None:
                            continue
                        group = page_group_members.get(path)
                        if group and self.settings.stability_seconds > 0 and any(
                            os.path.getmtime(page) + self.settings.stability_seconds > __import__('time').time()
                            or (c.execute("SELECT stable_count FROM files WHERE path=?", (str(page),)).fetchone() or [0])[0] < 2
                            for page in group
                        ):
                            unstable += 1
                            continue
                        if stable_count < 2 and self.settings.stability_seconds > 0 and (os.path.getmtime(path) + self.settings.stability_seconds > __import__('time').time()):
                            unstable += 1
                            continue
                        if not sha:
                            unstable += 1
                            continue
                        task = c.execute("SELECT id,status FROM tasks WHERE file_id=?", (file_row["id"],)).fetchone()
                        if not task:
                            key = hashlib.sha256(f"{sha}:{disease.name}:{patient.name}:{path.relative_to(root)}".encode()).hexdigest()
                            c.execute("INSERT INTO tasks(file_id,status,stage,idempotency_key,created_at,updated_at) VALUES(?,?,?,?,?,?)", (file_row["id"], "discovered", "discovered", key, now(), now()))
                            created += 1
                        elif task["status"] == "unstable":
                            # A scan is read-only for stable tasks. Refresh the
                            # timestamp only when an unstable task becomes ready.
                            c.execute("UPDATE tasks SET status='discovered',stage='discovered',updated_at=? WHERE file_id=?", (now(), file_row["id"]))
                        if group:
                            pending_report_members.append((int(c.execute("SELECT id FROM tasks WHERE file_id=?", (file_row["id"],)).fetchone()[0]), group))
                    for task_id, members in pending_report_members:
                        for page_number, member in enumerate(members, start=1):
                            row = c.execute("SELECT id FROM files WHERE path=?", (str(member),)).fetchone()
                            if row:
                                c.execute("INSERT OR IGNORE INTO report_members(task_id,file_id,page) VALUES(?,?,?)", (task_id, row["id"], page_number))
                    # Every task gets an explicit pre-OCR directory freeze,
                    # including a one-file directory and a standalone PDF.
                    # This makes the single-image path obey the same identity
                    # and late-arrival rules as a multi-page report.
                    for source_path in sorted(path for path in patient_files if path.is_file() and path.parent == directory and path.suffix.lower() in SUPPORTED):
                        file_row = c.execute("SELECT id,sha256 FROM files WHERE path=?", (str(source_path),)).fetchone()
                        task_row = c.execute("SELECT id FROM tasks WHERE file_id=?", (file_row["id"],)).fetchone() if file_row else None
                        if not task_row:
                            continue
                        task_id = int(task_row["id"])
                        if not c.execute("SELECT 1 FROM source_reports WHERE task_id=?", (task_id,)).fetchone():
                            member_rows = c.execute("SELECT m.file_id,m.page,f.sha256 FROM report_members m JOIN files f ON f.id=m.file_id WHERE m.task_id=? ORDER BY m.page", (task_id,)).fetchall()
                            if not member_rows:
                                c.execute("INSERT OR IGNORE INTO report_members(task_id,file_id,page) VALUES(?,?,1)", (task_id, file_row["id"]))
                                member_rows = [(file_row["id"], 1, file_row["sha256"])]
                            freeze_hash = hashlib.sha256("|".join(f"{row[0]}:{row[2] or ''}" for row in member_rows).encode()).hexdigest()
                            predecessor = c.execute("SELECT id FROM source_reports WHERE directory_path=? ORDER BY id DESC LIMIT 1", (str(directory),)).fetchone()
                            c.execute("INSERT INTO source_reports(task_id,directory_path,freeze_hash,status,predecessor_id,created_at) VALUES(?,?,?,'frozen',?,?)", (task_id, str(directory), freeze_hash, predecessor[0] if predecessor else None, now()))
            if full:
                # Keep history, but expose deleted source files as an actionable task error.
                for row in c.execute("SELECT * FROM files").fetchall():
                    if row["path"] not in seen_paths and Path(row["path"]).exists() is False:
                        c.execute("UPDATE tasks SET status='skipped',error_code='source_missing',error_message='源文件已不存在',updated_at=? WHERE file_id=? AND status NOT IN ('succeeded','succeeded_with_issues','skipped')", (now(), row["id"]))
        for directory in empty_dirs:
            self.repo.save_event("empty_disease_directory", {"path": directory})
        return {"discovered": discovered, "created": created, "unstable": unstable, "unsupported": skipped, "empty_disease_directories": empty_dirs}

