"""Rebuilds root.db and global.db here from tests/db_fixture.py.

Run it after changing the build or the fixture: python3 tests/db_conformance/regenerate.py
The Julia reader's tests read these two files together with cases.json, and
tests/test_db_conformance.py checks that they still match a fresh build.
"""
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from db_fixture import make_tree  # noqa: E402
from slurmdunk.db import build_global  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    tree = make_tree(Path(tmp))
    build_global(tree["global"])
    shutil.copyfile(tree["rootA"] / "results.db", HERE / "root.db")
    shutil.copyfile(tree["base"] / "global.db", HERE / "global.db")
print(f"Wrote {HERE / 'root.db'} and {HERE / 'global.db'}")
