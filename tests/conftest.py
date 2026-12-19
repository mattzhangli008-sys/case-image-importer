"""Keep test collection away from the live importer DB and inbox."""
import os
import tempfile
from pathlib import Path

_runtime = tempfile.TemporaryDirectory(prefix="importer-tests-")
os.environ["IMPORT_DB"] = str(Path(_runtime.name) / "tests.sqlite3")
os.environ["IMPORT_ROOT"] = str(Path(_runtime.name) / "inbox")
