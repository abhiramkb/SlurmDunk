"""The query cases of tests/db_conformance/cases.json, which the Julia reader
(julia/SlurmDunkDB) must pass too, on a fresh build and on the committed databases."""
import json
import os
import sqlite3
import warnings
from pathlib import Path

import pytest

from slurmdunk.db import build_global, open as open_db

from db_fixture import make_tree

HERE = Path(__file__).resolve().parent / "db_conformance"
CASES = json.loads((HERE / "cases.json").read_text())
COMMITTED = {"root": HERE / "root.db", "global": HERE / "global.db"}
# Columns that hold paths of the temporary tree, or times taken from its files
VOLATILE = {"root", "git_repo", "run_time", "run_time_source", "json_file", "save_dir", "run_dir",
            "checkpoint_path", "path", "mtime", "since_repo"}


@pytest.fixture(scope="module")
def fresh(tmp_path_factory):
    tree = make_tree(tmp_path_factory.mktemp("tree"))
    build_global(tree["global"])
    return {"root": tree["rootA"] / "results.db", "global": tree["base"] / "global.db"}


def check(db_path: Path, case: dict) -> None:
    with open_db(db_path) as db, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = db.select(case["request"], include_superseded=case.get("include_superseded", False))
    expect = case["expect"]
    assert [r["job_id"] for r in res.rows] == expect["job_ids"]
    assert [r["fallback"] for r in res.rows] == expect["fallback"]
    assert [r["n_equivalent"] for r in res.rows] == expect["n_equivalent"]
    assert res.missing == expect["missing"]
    assert [[n.kind, n.point] for n in res.warnings] == expect["notes"]
    with open_db(db_path) as db:
        files = db.artifacts(res)
    assert [[a["job_id"], a["kind"], os.path.basename(a["path"])] for a in files] == expect["artifacts"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_case_on_fresh_build(fresh, case):
    check(fresh[case["db"]], case)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_case_on_committed_database(case):
    check(COMMITTED[case["db"]], case)


def table(path: Path, name: str):
    conn = sqlite3.connect(path)
    try:
        cur = conn.execute(f"SELECT * FROM {name} ORDER BY rowid")
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        if name == "artifacts":  # the file, not where the temporary tree was
            for r in rows:
                r["name"] = os.path.basename(r["path"])
        return [{c: v for c, v in r.items() if c not in VOLATILE} for r in rows]
    finally:
        conn.close()


@pytest.mark.parametrize("which", ["root", "global"])
def test_committed_databases_are_current(fresh, which):
    # If this fails after a change to the build or the fixture, run tests/db_conformance/regenerate.py
    for name in ("runs", "columns", "aliases", "artifacts"):
        assert table(COMMITTED[which], name) == table(fresh[which], name), name
