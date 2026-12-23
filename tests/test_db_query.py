"""Reading a results database from Python (slurmdunk.db.query). The selection rules
themselves are in test_db_conformance.py, shared with the Julia reader."""
import sqlite3
from pathlib import Path

import pytest

import slurmdunk.db as sddb
from slurmdunk.db import QueryWarning

ROOT_DB = Path(__file__).resolve().parent / "db_conformance" / "root.db"


@pytest.fixture
def db():
    with sddb.open(ROOT_DB) as database:
        yield database


def test_codes(db):
    codes = db.codes()
    assert [c["code"] for c in codes] == ["prog-L-py", "prog-T-kcbk-py", "prog-T-py", "prog-T-py"]
    # per commit: the old one has its one superseded run
    t = {c["git_commit"][:7]: c for c in codes if c["code"] == "prog-T-py"}
    assert {k: (c["runs"], c["superseded"]) for k, c in t.items()} == {"d999723": (1, 1), "646036d": (12, 0)}
    assert set(t["646036d"]["experiments"].split(",")) == {"betascan", "highprec", "scaling"}


def test_values_and_columns(db):
    assert db.values("dipole") == [{"value": "/dip/bks/0.dat", "runs": 1}, {"value": "dip-median", "runs": 14}]
    assert {c["name"] for c in db.columns("quality")} == {"neval"}
    with pytest.raises(KeyError, match="no column 'nope'"):
        db.values("nope")


def test_warnings_are_emitted_once_per_kind(db):
    with pytest.warns(QueryWarning) as record:
        res = db.select(code="prog-T-py", dipole="dip-median", beta=[0.3, 0.5, 0.6], neval=1e8)
    messages = [str(w.message) for w in record]
    assert len(messages) == 2  # one fallback, one missing (listing both points)
    assert messages[0].startswith("fallback:") and "using neval=1600000000" in messages[0]
    assert messages[1].startswith("missing:") and "beta=0.5" in messages[1] and "beta=0.6" in messages[1]
    assert [n.kind for n in res.warnings] == ["fallback", "missing", "missing"]
    assert res.missing == [{"code": "prog-T-py", "dipole": "dip-median", "beta": 0.5},
                           {"code": "prog-T-py", "dipole": "dip-median", "beta": 0.6}]


def test_rows_carry_every_column(db):
    res = db.select({"code": "prog-L-py"})
    assert len(res) == 1 and res.columns[-2:] == ["fallback", "n_equivalent"]
    row = res.rows[0]
    assert set(row) == set(res.columns) and row["result"] == 3.2 and row["cores"] == 16


@pytest.mark.parametrize("request_, error, match", [
    ({"nope": 1}, KeyError, "no column 'nope'"),
    ({"result": 1.0}, ValueError, "is an output column"),
    ({"cores": 8}, ValueError, "is an info column"),
    ({"neval": [1e8, 4e8]}, ValueError, "give one number"),
    ({"beta": []}, ValueError, "empty list"),
])
def test_bad_requests(db, request_, error, match):
    with pytest.raises(error, match=match):
        db.select(request_)


def test_format_is_checked(tmp_path):
    path = tmp_path / "x.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('format', '99')")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="format 99"):
        sddb.open(path)
    with pytest.raises(FileNotFoundError):
        sddb.open(tmp_path / "missing.db")


def test_to_pandas(db):
    pd = pytest.importorskip("pandas")
    frame = db.select(code="prog-L-py").to_pandas()
    assert isinstance(frame, pd.DataFrame) and len(frame) == 1


def test_artifacts(db):
    with pytest.warns(QueryWarning, match="fallback"):
        res = db.select(code="prog-T-py", dipole="dip-median", beta=[0.2, 0.3], neval=1e8)
    grids = db.artifacts(res, kind="vegas_grid")
    assert [a["job_id"] for a in grids] == ["100_A0_L3", "300_A0_L2"]
    assert set(grids[0]) == {"root", "experiment", "job_id", "kind", "path", "size", "mtime"}
    # rows of the same run give its files once; several kinds at a time
    assert len(db.artifacts(res.rows + res.rows, kind=["vegas_grid", "checkpoint"])) == 3
    assert db.artifacts([]) == []


def test_artifacts_without_the_table(tmp_path):
    import shutil
    path = tmp_path / "old.db"
    shutil.copyfile(ROOT_DB, path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE artifacts")
    conn.commit()
    conn.close()
    with sddb.open(path) as old:
        assert old.artifacts(old.select(code="prog-L-py")) == []
