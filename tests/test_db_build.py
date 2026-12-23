"""Building root and global results databases (slurmdunk.db.build, 'slurmdunk db build')."""
import json
import os
import sqlite3

import pytest
import yaml

from slurmdunk.db import BuildError, DefinitionError, build_global, build_root
from slurmdunk.db.build import canonical_value, point_key
from slurmdunk.db.definitions import match_patterns

from conftest import slurmdunk
from db_fixture import make_tree, run, write_experiment


@pytest.fixture
def tree(tmp_path):
    return make_tree(tmp_path)


def rows_of(path, sql="SELECT * FROM runs"):
    conn = sqlite3.connect(path)
    try:
        cur = conn.execute(sql)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def edit_yaml(path, change):
    data = yaml.safe_load(path.read_text())
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def test_root_database(tree):
    built = build_root(tree["rootA"])
    path = tree["rootA"] / "results.db"
    assert built.output == path and path.is_file()

    rows = {r["job_id"]: r for r in rows_of(path)}
    assert len(rows) == 15
    # identity columns first, then the experiments' own columns
    columns = list(next(iter(rows.values())))
    assert columns[:8] == ["root", "experiment", "code", "dipole", "point_key", "superseded", "run_time",
                           "run_time_source"]
    assert rows["9001"]["code"] == "prog-T-kcbk-py" and rows["9001"]["dipole_path"] == "/dip/median.dat"
    assert rows["200_A0_L6"]["code"] == "prog-L-py"
    assert rows["200_A0_L7"]["dipole"] == "/dip/bks/0.dat"  # no alias: the raw value
    assert rows["200_A0_L5"]["superseded"] == 1 and rows["200_A0_L1"]["superseded"] == 0

    roles = {r["name"]: r for r in rows_of(path, "SELECT * FROM columns")}
    assert roles["neval"]["role"] == "quality" and roles["neval"]["better"] == "higher"
    assert roles["neval"]["rtol"] == 1e-6 and roles["Q"]["rtol"] == 1e-9
    assert {roles[c]["role"] for c in ("code", "dipole", "Q", "beta")} == {"key"}
    assert {roles[c]["role"] for c in ("cores", "job_duration", "dipole_path", "executable", "script_file")} == {"info"}
    assert roles["dipole_path"]["source"] == "alias_field" and roles["job_duration"]["source"] == "builtin"

    meta = dict((r["key"], r["value"]) for r in rows_of(path, "SELECT * FROM meta"))
    assert meta["kind"] == "root" and json.loads(meta["alias_kinds"]) == ["code", "dipole"]
    assert [os.path.basename(d["path"]) for d in json.loads(meta["definitions"])] == ["database.yaml", "shared.yaml"]
    assert len(rows_of(path, "SELECT * FROM sources")) == 4


def test_point_key_is_the_physics_point(tree):
    build_root(tree["rootA"])
    rows = {r["job_id"]: r for r in rows_of(tree["rootA"] / "results.db")}
    # cores, neval (within or beyond rtol), run time and experiment don't count...
    same = {rows[j]["point_key"] for j in ("100_A0_L1", "100_A0_L3", "200_A0_L2")}
    assert len(same) == 1
    assert rows["300_A0_L1"]["point_key"] == rows["300_A0_L2"]["point_key"]
    # ...a key value, the code or the dipole does
    assert rows["200_A0_L1"]["point_key"] != rows["200_A0_L4"]["point_key"]          # xmax
    assert rows["200_A0_L2"]["point_key"] not in (rows["200_A0_L6"]["point_key"],    # L code
                                                  rows["200_A0_L7"]["point_key"])     # other dipole


def test_canonical_values():
    assert canonical_value(0.1 + 0.2) == canonical_value(0.3)
    assert canonical_value(705.0) == 705 and canonical_value("705") == 705 and canonical_value("1e8") == 100000000
    assert canonical_value(True) == 1 and canonical_value("abc") == "abc" and canonical_value(float("nan")) == "nan"
    # empty values are left out, so a key column other experiments add doesn't change a row's key
    assert point_key({"a": 1, "b": None}, ["a", "b"]) == point_key({"a": 1.0}, ["a", "b"])


@pytest.mark.parametrize("text, patterns, expected", [
    ("kcbk_median", ["kcbk_*"], True),
    ("median", ["!kcbk_*"], True),
    ("kcbk_median", ["!kcbk_*"], False),
    ("largeQ_x", ["!kcbk_*", "!largeQ_*"], False),    # excluded by either
    ("median_x", ["median_*", "allbks_*"], True),     # one of the plain globs
    ("median_xla", ["median_*", "!*_xla"], False),
])
def test_patterns(text, patterns, expected):
    assert match_patterns(text, patterns) is expected


def test_undeclared_column_fails_naming_it(tree):
    write_experiment(tree["rootA"] / "extra", [dict(run("500_A0_L1", "prog_T.py", tree["new"], tree["repo"],
                                                        2.0, 0.2, 1e8, None, 1.0), mystery=3)])
    with pytest.raises(BuildError, match=r"(?s)no role.*mystery  \(extra\)"):
        build_root(tree["rootA"])


def test_ambiguous_alias_fails(tree):
    edit_yaml(tree["rootA"] / "database.yaml", lambda d: d["aliases"]["code"]["names"].update(
        {"also-T": {"match": {"executable": "*prog_T.py"}}}))
    with pytest.raises(BuildError, match="more than one 'code' alias"):
        build_root(tree["rootA"])


def test_rename_onto_an_existing_column_fails(tree):
    write_experiment(tree["rootA"] / "both", [{"job_id": "1", "dipole": "a", "dipole_path": "b"}])
    with pytest.raises(BuildError, match="has both 'dipole' and 'dipole_path'"):
        build_root(tree["rootA"])


def test_rename_limited_to_experiments(tree):
    edit_yaml(tree["rootA"] / "database.yaml", lambda d: d.update(
        rename=[{"from": "dipole", "to": "dipole_path", "experiments": "kcbk_*"}]))
    write_experiment(tree["rootA"] / "both", [{"job_id": "1", "dipole": "a", "dipole_path": "b"}])
    with pytest.raises(BuildError, match="'dipole'.*uses for something else"):
        build_root(tree["rootA"])  # not renamed there, so 'dipole' clashes with the alias kind


def test_include_conflict_and_cycle(tree):
    edit_yaml(tree["rootA"] / "database.yaml", lambda d: d.update(columns={"neval": "key"}))
    with pytest.raises(DefinitionError, match="column 'neval' is defined differently"):
        build_root(tree["rootA"])
    edit_yaml(tree["base"] / "shared.yaml", lambda d: d.update(include=["rootA/database.yaml"]))
    with pytest.raises(DefinitionError, match="include cycle"):
        build_root(tree["rootA"])


def test_alias_field_must_stay_info(tree):
    edit_yaml(tree["rootA"] / "database.yaml", lambda d: d["columns"].update(script_file="key"))
    with pytest.raises(DefinitionError, match="field of alias kind 'code'"):
        build_root(tree["rootA"])


def test_bad_definitions_are_reported(tree):
    edit_yaml(tree["base"] / "shared.yaml", lambda d: d["columns"].update(neval={"role": "quality"}))
    with pytest.raises(DefinitionError, match="better: higher"):
        build_root(tree["rootA"])


def test_since_commit_must_exist(tree):
    edit_yaml(tree["rootA"] / "database.yaml",
              lambda d: d["aliases"]["code"]["names"]["prog-T-py"]["since"].update(commit="0123456"))
    with pytest.raises(BuildError, match="since commit '0123456' not found"):
        build_root(tree["rootA"])


def test_run_time_sources(tree):
    json_path = tree["base"] / "9001.json"
    json_path.write_text("{}")
    os.utime(json_path, (1767225600, 1767225600))  # 2026-01-01T00:00:00Z
    write_experiment(tree["rootA"] / "kcbk_legacy2", [
        {"job_id": "9002", "Q": 2.0, "x": 0.01, "beta": 0.3, "xmax": 160.0, "neval": 1e8, "dipole": "/dip/median.dat",
         "result": 1.0, "error": 0.1, "script_file": "prog_T.py", "json": str(json_path)}])
    build_root(tree["rootA"])
    rows = {r["job_id"]: r for r in rows_of(tree["rootA"] / "results.db")}
    assert (rows["100_A0_L1"]["run_time"], rows["100_A0_L1"]["run_time_source"]) == ("2026-12-02T10:00:00Z", "run_end")
    assert (rows["9002"]["run_time"], rows["9002"]["run_time_source"]) == ("2026-01-01T00:00:00Z", "json_mtime")
    assert rows["9001"]["run_time_source"] == "db_mtime"  # its JSON is gone


def test_global_database(tree):
    built = build_global(tree["global"])
    path = tree["base"] / "global.db"
    rows = rows_of(path)
    assert len(rows) == 16 and {r["root"] for r in rows} == {str(tree["rootA"]), str(tree["rootB"])}
    assert (tree["rootA"] / "results.db").is_file() and (tree["rootB"] / "results.db").is_file()
    assert built.kind == "global"
    names = {(r["kind"], r["name"]) for r in rows_of(path, "SELECT * FROM aliases")}
    assert ("code", "prog-T-py") in names and ("code", "prog-T-kcbk-py") in names


def test_global_roots_must_agree_on_roles(tree):
    edit_yaml(tree["rootB"] / "database.yaml", lambda d: d.update(include=[], columns={
        **yaml.safe_load((tree["base"] / "shared.yaml").read_text())["columns"], "cores": "key"},
        aliases={**d["aliases"], **yaml.safe_load((tree["base"] / "shared.yaml").read_text())["aliases"]}))
    with pytest.raises(BuildError, match="column 'cores' is info in one root and key"):
        build_global(tree["global"])


def test_cli(tree):
    out = slurmdunk("db", "build", tree["rootA"], "-o", tree["base"] / "a.db", cwd=tree["base"])
    assert out.returncode == 0, out.stderr
    assert "[SUCCESS] Wrote 15 row(s)" in out.stdout and "dipole: 1 row(s) have no alias" in out.stderr
    assert (tree["base"] / "a.db").is_file() and not (tree["rootA"] / "results.db").exists()

    out = slurmdunk("db", "build", "global.yaml", cwd=tree["base"])
    assert out.returncode == 0, out.stderr
    assert (tree["base"] / "global.db").is_file()

    write_experiment(tree["rootA"] / "extra", [{"job_id": "1", "mystery": 1}])
    out = slurmdunk("db", "build", tree["rootA"], cwd=tree["base"])
    assert out.returncode == 1 and out.stderr.startswith("[ERROR]") and "Traceback" not in out.stderr


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------

def artifacts_of(path):
    return rows_of(path, "SELECT * FROM artifacts")


def test_artifacts(tree):
    built = build_root(tree["rootA"])
    path = tree["rootA"] / "results.db"
    rows = {r["job_id"]: r for r in rows_of(path)}
    assert rows["100_A0_L1"]["run_dir"] == str(tree["rootA"] / "scaling" / "100_A0_L1")  # via json_file
    assert rows["9001"]["run_dir"] == str(tree["rootA"] / "kcbk_legacy" / "9001")       # via save_dir
    assert rows["200_A0_L1"]["run_dir"] is None and rows["200_A0_L4"]["run_dir"] is None  # shared folder
    assert rows["100_A0_L4"]["run_dir"] is None                                          # its folder is gone
    assert any("shared by several runs" in w and "betascan/shared" in w for w in built.warnings)

    files = artifacts_of(path)
    assert len(files) == 22 and not any("stray.txt" in f["path"] for f in files)
    by_run = {}
    for f in files:
        by_run.setdefault(f["job_id"], {})[os.path.basename(f["path"])] = f["kind"]
    assert by_run["100_A0_L1"] == {"grid_niter_10_neval_100000000_beta_0.2.json": "vegas_grid", "notes.log": None,
                                   "result.json": "result", "result_mcint_neval_100000000_beta_0.2.txt": "mcint"}
    assert by_run["300_A0_L2"]["ckpt_300.h5"] == "checkpoint"  # outside its folder, through {checkpoint_path}
    sizes = {os.path.basename(f["path"]): f["size"] for f in files if f["job_id"] == "300_A0_L2"}
    assert sizes["ckpt_300.h5"] == 4
    assert any(m.startswith("artifacts: 6/15 run(s) have a folder; 22 file(s)") for m in built.messages)

    roles = {r["name"]: r for r in rows_of(path, "SELECT * FROM columns")}
    assert roles["run_dir"]["role"] == "info" and roles["run_dir"]["source"] == "added"


def test_run_folder_order_and_override(tree):
    # json_dir comes before save_dir when both exist
    first, second = tree["base"] / "first", tree["base"] / "second"
    for folder in (first, second):
        folder.mkdir()
        (folder / "x.txt").write_text("x")
    write_experiment(tree["rootA"] / "both", [dict(
        run("600_A0_L1", "prog_T.py", tree["new"], tree["repo"], 2.0, 0.6, 1e8, None, 1.0),
        json_file=str(first / "result.json"), save_dir=str(second))])
    build_root(tree["rootA"])
    rows = {r["job_id"]: r for r in rows_of(tree["rootA"] / "results.db")}
    assert rows["600_A0_L1"]["run_dir"] == str(first)

    # run_dir in the definitions replaces the default list
    edit_yaml(tree["rootA"] / "database.yaml", lambda d: d.update(artifacts={"run_dir": "{save_dir}"}))
    build_root(tree["rootA"])
    rows = {r["job_id"]: r for r in rows_of(tree["rootA"] / "results.db")}
    assert rows["600_A0_L1"]["run_dir"] == str(second)
    assert rows["100_A0_L1"]["run_dir"] is None and rows["9001"]["run_dir"] is not None


def test_artifact_definitions_must_agree(tree):
    edit_yaml(tree["rootA"] / "database.yaml",
              lambda d: d.update(artifacts={"kinds": {"vegas_grid": "other_*.json"}}))
    with pytest.raises(DefinitionError, match="artifact kind 'vegas_grid' is defined differently"):
        build_root(tree["rootA"])
    edit_yaml(tree["rootA"] / "database.yaml", lambda d: d.update(artifacts={"run_dir": "{save_dir}"}))
    edit_yaml(tree["base"] / "shared.yaml", lambda d: d["artifacts"].update(run_dir=["{json_dir}"]))
    with pytest.raises(DefinitionError, match="artifacts.run_dir is defined differently"):
        build_root(tree["rootA"])


def test_run_dir_is_a_reserved_column(tree):
    write_experiment(tree["rootA"] / "clash", [{"job_id": "1", "run_dir": "/x"}])
    with pytest.raises(BuildError, match="'run_dir'.*uses for something else"):
        build_root(tree["rootA"])
