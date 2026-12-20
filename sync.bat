@goto :run_sync
# Python reads this file with -x, skipping the first line. The Windows
# launcher is at the bottom so an old deployment needs only this file.
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REMOTE = "https://github.com/mattzhangli008-sys/case-image-importer.git"
BRANCH = "main"


def git(folder, *args):
    output = subprocess.check_output(["git", *args], cwd=folder)
    return output.decode("utf-8", errors="replace").rstrip("\r\n")


def checked_files(folder, revision):
    files = []
    for entry in git(folder, "ls-tree", "-rz", revision).split("\0"):
        if not entry:
            continue
        info, name = entry.split("\t", 1)
        path = Path(name)
        top = path.parts[0].lower()
        leaf = path.name.lower()
        if (info.split()[0] not in {"100644", "100755"}
                or top in {"data", "outputs", ".venv", ".venv-dev", ".git", ".sync-in-progress"}
                or top == ".env" or (top.startswith(".env.") and top != ".env.example")
                or leaf.endswith((".db", ".sqlite")) or ".sqlite3" in leaf or leaf.endswith(".log") or ".log." in leaf):
            raise RuntimeError(f"Refusing to deploy protected or unsupported path: {name}")
        # Avoid writing through a directory link into another location.
        target = ROOT / path
        if target.resolve() != target or target.is_symlink():
            raise RuntimeError(f"Linked deployment path: {name}")
        files.append(path)
    if Path("app/main.py") not in files or Path("requirements.txt") not in files:
        raise RuntimeError("The branch does not contain the importer.")
    return files


def bootstrap():
    if not (ROOT / "app/main.py").is_file() or not (ROOT / "requirements.txt").is_file():
        raise RuntimeError("Place sync.bat in the importer folder next to requirements.txt.")
    print("Connecting existing deployment to origin/main ...", flush=True)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".sync-") as temp:
        stage = Path(temp)
        git(ROOT, "clone", "--single-branch", "--branch", BRANCH, REMOTE, str(stage))
        files = checked_files(stage, "HEAD")
        backup = Path(tempfile.mkdtemp(dir=ROOT.parent, prefix=(
            ROOT.name + "-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-"
        )))
        print(f"Backup of replaced files: {backup}", flush=True)
        for path in files:
            current = ROOT / path
            if current.exists():
                if not current.is_file():
                    raise RuntimeError(f"Expected a file: {current}")
                (backup / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(current, backup / path)

        installed = []
        try:
            for path in files:
                (ROOT / path).parent.mkdir(parents=True, exist_ok=True)
                os.replace(stage / path, ROOT / path)
                installed.append(path)
            # Only mark this directory as a checkout after all files are in place.
            (stage / ".git").rename(ROOT / ".git")
        except BaseException:
            print(f"Restoring previous files from {backup} ...", flush=True)
            for path in reversed(installed):
                if (backup / path).exists():
                    shutil.copy2(backup / path, ROOT / path)
                else:
                    (ROOT / path).unlink()
            raise


def restore_stash(stash):
    try:
        git(ROOT, "stash", "apply", "--index", stash)
        print("Restored the local tracked changes after the update failed.", flush=True)
    except (OSError, subprocess.CalledProcessError) as restore_error:
        print(f"Local changes remain preserved in stash {stash}; restore manually if needed: {restore_error}", flush=True)


def update():
    if not (ROOT / ".git").is_dir() or git(ROOT, "rev-parse", "--show-prefix"):
        raise RuntimeError("Expected a standalone Git checkout.")
    if git(ROOT, "config", "--get", "remote.origin.url") != REMOTE:
        raise RuntimeError("Unexpected origin. Check git remote -v before syncing.")
    if git(ROOT, "branch", "--show-current") != BRANCH:
        raise RuntimeError("Expected branch main. No branches were switched.")

    print("Checking origin/main ...", flush=True)
    git(ROOT, "fetch", "origin", f"refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
    old = git(ROOT, "rev-parse", "HEAD")
    new = git(ROOT, "rev-parse", f"refs/remotes/origin/{BRANCH}")
    if old != new and git(ROOT, "merge-base", old, new) != old:
        raise RuntimeError("Local commits or rewritten history. Cannot fast-forward safely.")
    previous = checked_files(ROOT, old)
    incoming = checked_files(ROOT, new)

    # Keep local tracked edits recoverable, then let the deployment match origin/main.
    saved_stash = None
    if git(ROOT, "status", "--porcelain", "--untracked-files=no"):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        print("Saving tracked local changes to a Git stash ...", flush=True)
        git(ROOT, "stash", "push", "-m", f"case-image-importer sync backup {stamp}")
        saved_stash = git(ROOT, "rev-parse", "refs/stash")
        print(f"Local changes preserved in stash {saved_stash[:12]}.", flush=True)
        try:
            git(ROOT, "reset", "--hard", old)
        except BaseException:
            restore_stash(saved_stash)
            raise

    if old == new:
        print(f"Already up to date ({old[:12]}).")
        return False

    # The first deployment may predate the commit adding this launcher.
    launcher = Path("sync.bat")
    saved = None
    if launcher not in previous and launcher in incoming and (ROOT / launcher).is_file():
        backup = Path(tempfile.mkdtemp(dir=ROOT / ".git", prefix="sync-backup-"))
        saved = backup / launcher
        (ROOT / launcher).rename(saved)
        print(f"Previous launcher saved to {saved}", flush=True)
    try:
        print(git(ROOT, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", new))
    except BaseException:
        if saved and not (ROOT / launcher).exists():
            saved.rename(ROOT / launcher)
        if saved_stash:
            restore_stash(saved_stash)
        raise
    return True


def main():
    if not shutil.which("git"):
        raise RuntimeError("Install Git for Windows and reopen the terminal.")
    lock = ROOT / ".sync-in-progress"
    try:
        lock.mkdir()
    except FileExistsError:
        raise RuntimeError("Another sync may be running. Check .sync-in-progress.") from None
    try:
        if os.path.lexists(ROOT / ".git"):
            if not update():
                return
        else:
            bootstrap()
    finally:
        lock.rmdir()
    print("Synced to", git(ROOT, "rev-parse", "--short", "HEAD"))
    print("When imports are idle, run restart.bat to load the new code.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Sync failed: {exc}")

r"""
:run_sync
@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "pyversion="
set "runner=%~dp0.venv\Scripts\python.exe"
"%runner%" -I -c "import sys; sys.exit(sys.version_info[:2] != (3, 11))" >nul 2>&1
if not errorlevel 1 goto :launch
set "runner=py"
py -3.11 -I -c "import sys" >nul 2>&1
if not errorlevel 1 (
    set "pyversion=-3.11"
    goto :launch
)
set "runner=python"
python -I -c "import sys; sys.exit(sys.version_info[:2] != (3, 11))" >nul 2>&1
if errorlevel 1 (
    echo Python 3.11 is required. Check the importer installation.
    if /i not "%~1"=="--no-pause" pause
    exit /b 1
)
:launch
rem Parse this whole block before sync can replace the running BAT file.
(
    "%runner%" %pyversion% -I -x "%~f0"
    if errorlevel 1 (
        if /i not "%~1"=="--no-pause" pause
        exit /b 1
    )
    if /i not "%~1"=="--no-pause" pause
    exit /b 0
)
"""
