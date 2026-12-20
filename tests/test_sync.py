"""Exercise the single-file Windows updater with a local Git origin."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "sync.bat"


class SyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.origin = self.base / "origin"
        self.server = self.base / "旧部署 (test)"
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_TERMINAL_PROMPT="0")
        for root in (self.origin, self.server):
            (root / "app").mkdir(parents=True)
            (root / "requirements.txt").write_text("test")
        self.git(self.origin, "init", "-b", "main")
        (self.origin / "app/main.py").write_text("one")
        (self.origin / ".gitignore").write_text("*.local\n")
        (self.server / "app/main.py").write_text("legacy")
        self.local = [".env", ".venv/config", "data/db.sqlite3", "outputs/a", "custom.txt"]
        for name in self.local:
            path = self.server / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("keep")
        # Use a local URL rewrite so the BAT runs unchanged, including origin checks.
        url = next(line.split('"')[1] for line in SCRIPT.read_text().splitlines()
                   if line.startswith("REMOTE = "))
        self.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{self.origin.as_uri()}.insteadOf",
                        GIT_CONFIG_VALUE_0=url)
        shutil.copyfile(SCRIPT, self.server / SCRIPT.name)
        shutil.copyfile(SCRIPT, self.origin / SCRIPT.name)
        self.commit()

    def git(self, folder, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=folder, env=self.env, text=True
        ).strip()

    def commit(self):
        self.git(self.origin, "add", "-f", ".")
        self.git(self.origin, "commit", "-qm", "test")

    def sync(self, success=True):
        bat = self.server / SCRIPT.name
        command = (["cmd.exe", "/d", "/c", "call", str(bat), "--no-pause"]
                   if os.name == "nt" else [sys.executable, "-I", "-x", str(bat)])
        result = subprocess.run(command, cwd=self.base, env=self.env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        for name in self.local:
            self.assertEqual((self.server / name).read_text(), "keep")
        return result.stdout + result.stderr

    def test_bootstrap_noop_and_update(self):
        self.sync()
        backup, = self.base.glob("*-backup-*")
        self.assertEqual((backup / "app/main.py").read_text(), "legacy")
        self.assertFalse((backup / ".env").exists())
        self.assertIn(b"Already up to date", self.sync())
        (self.origin / "app/main.py").write_text("two")
        self.commit()
        self.sync()
        self.assertEqual((self.server / "app/main.py").read_text(), "two")
        self.assertEqual(self.git(self.server, "rev-parse", "HEAD"), self.git(self.origin, "rev-parse", "HEAD"))

    def test_launcher_added_after_bootstrap(self):
        (self.origin / SCRIPT.name).unlink()
        self.commit()
        self.sync()
        shutil.copyfile(SCRIPT, self.origin / SCRIPT.name)
        self.commit()
        self.sync()
        self.assertIn(b"Already up to date", self.sync())
        self.assertEqual(self.git(self.server, "ls-files", SCRIPT.name), SCRIPT.name)

    def test_interrupted_install_rolls_back(self):
        # Force a file / directory conflict after earlier files were installed.
        (self.server / "zzz").write_text("local")
        (self.origin / "zzz").mkdir()
        (self.origin / "zzz/test").write_text("incoming")
        self.commit()
        self.sync(False)
        self.assertEqual((self.server / "app/main.py").read_text(), "legacy")
        self.assertEqual((self.server / "zzz").read_text(), "local")
        self.assertFalse((self.server / ".git").exists())
        self.assertFalse((self.server / ".gitignore").exists())

    def test_dirty_checkout_is_backed_up_and_updated(self):
        self.sync()
        (self.server / "app/main.py").write_text("local")
        (self.origin / "app/main.py").write_text("two")
        self.commit()
        output = self.sync()
        self.assertIn(b"Local changes preserved in stash", output)
        self.assertEqual((self.server / "app/main.py").read_text(), "two")
        saved = self.git(self.server, "rev-parse", "refs/stash")
        patch = self.git(self.server, "stash", "show", "-p", saved)
        self.assertIn("+local", patch)
        self.assertEqual(self.git(self.server, "rev-parse", "HEAD"), self.git(self.origin, "rev-parse", "HEAD"))

    def test_dirty_checkout_with_no_remote_update_is_cleaned(self):
        self.sync()
        (self.server / "app/main.py").write_text("local")
        output = self.sync()
        self.assertIn(b"Local changes preserved in stash", output)
        self.assertIn(b"Already up to date", output)
        self.assertEqual((self.server / "app/main.py").read_text(), "one")
        self.assertTrue(self.git(self.server, "rev-parse", "refs/stash"))

    def test_failed_update_restores_stashed_changes(self):
        self.sync()
        (self.server / "app/main.py").write_text("local")
        (self.server / "collision.local").write_text("keep")
        (self.origin / "app/main.py").write_text("two")
        (self.origin / "collision.local").write_text("remote")
        self.commit()
        output = self.sync(False)
        self.assertIn(b"Restored the local tracked changes", output)
        self.assertEqual((self.server / "app/main.py").read_text(), "local")
        self.assertTrue(self.git(self.server, "rev-parse", "refs/stash"))

    def test_protected_file_before_and_after_bootstrap(self):
        (self.origin / ".env").write_text("unsafe")
        self.commit()
        self.assertIn(b"protected", self.sync(False))
        self.assertFalse((self.server / ".git").exists())
        self.assertEqual((self.server / "app/main.py").read_text(), "legacy")
        (self.origin / ".env").unlink()
        self.commit()
        self.sync()
        (self.origin / "data").mkdir()
        (self.origin / "data/db.sqlite3").write_text("unsafe")
        self.commit()
        self.assertIn(b"protected", self.sync(False))

    def test_ignored_file_collision(self):
        self.sync()
        (self.server / "secret.local").write_text("local")
        (self.origin / "secret.local").write_text("remote")
        self.commit()
        self.sync(False)
        self.assertEqual((self.server / "secret.local").read_text(), "local")

    def test_clone_failure_leaves_legacy_deployment(self):
        shutil.rmtree(self.origin)
        self.sync(False)
        self.assertFalse((self.server / ".git").exists())
        self.assertEqual((self.server / "app/main.py").read_text(), "legacy")


if __name__ == "__main__":
    unittest.main()
