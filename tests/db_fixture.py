"""A synthetic tree of roots and experiment databases for the results-database tests.

rootA holds a scaling test, a beta scan, a high-precision run set and an old-style
(Code-Orchestrator) experiment; rootB one more experiment; global.yaml combines both.
The same tree backs tests/db_conformance, whose cases the Python and Julia readers
must both pass.

Some runs have a folder of files (artifacts): found through json_file, through
save_dir (the old-style run, whose json path is gone), or shared by two runs (so
neither gets it); one run also wrote a checkpoint outside its folder.

Commit hashes are deterministic (fixed author, committer and dates), and every
SlurmDunk-style row has a run_end, so the databases built from this tree differ only
in the absolute paths and file times they record.
"""
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import yaml

from slurmdunk.collect import table_cells, write_sqlite

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.org", "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}

SHARED = {
    "columns": {
        "Q": "key", "x": "key", "beta": "key", "xmax": "key",
        "neval": {"role": "quality", "better": "higher", "rtol": 1e-6},
        "cores": "info", "result": "output", "error": "output",
    },
    "aliases": {
        "dipole": {"field": "dipole_path", "names": {"dip-median": {"match": {"dipole_path": "/dip/median.dat"}}}},
    },
    "artifacts": {
        "kinds": {
            "vegas_grid": "grid_*.json",
            "mcint": "result_mcint_*.txt",
            "result": ["result.json", "result_neval_*.json"],
            "checkpoint": "{checkpoint_path}",
        },
    },
}


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, **GIT_ENV)
    return subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


def make_repo(path: Path) -> List[str]:
    """A repository with two commits; returns [old, new]."""
    path.mkdir(parents=True, exist_ok=True)  # run folders may already be in it
    _git(path, "init", "-q", "-b", "main")
    commits = []
    for text in ("old", "new"):
        (path / "prog_T.py").write_text(text + "\n")
        _git(path, "add", "prog_T.py")
        _git(path, "commit", "-q", "-m", text)
        commits.append(_git(path, "rev-parse", "HEAD"))
    return commits


def write_experiment(path: Path, rows: List[Dict[str, Any]]) -> None:
    columns: List[str] = []
    for row in rows:
        columns += [c for c in row if c not in columns]
    path.mkdir(parents=True, exist_ok=True)  # run folders may already be in it
    cells, types = table_cells(columns, rows)
    write_sqlite(path / "results.db", columns, cells, types)


def run_folder(folder: Path, neval, beta, notes: bool = False) -> Path:
    """A run's folder as the dip-trip codes leave it, optionally with an unlabelled file."""
    folder.mkdir(parents=True)
    (folder / f"grid_niter_10_neval_{int(neval)}_beta_{beta}.json").write_text('{"grid": [0, 1]}\n')
    (folder / f"result_mcint_neval_{int(neval)}_beta_{beta}.txt").write_text("1.0 0.001\n")
    (folder / "result.json").write_text('{"result": 1.0}\n')
    if notes:
        (folder / "notes.log").write_text("not a declared kind\n")
    return folder


def run(job_id: str, code: str, commit: str, repo: Path, Q, beta, neval, run_end, result,
        xmax=160.0, dipole="/dip/median.dat", cores=16, status="completed", **extra) -> Dict[str, Any]:
    return {
        "job_id": job_id, "indicator": job_id.split("_", 1)[1], "array_task_id": 0, "status": status,
        "exit_code": 0 if status == "completed" else 1, "job_duration": 10.0, "run_end": run_end,
        "log_file": f"{job_id}.out", "executable": f"/code/{code}", "git_repo": str(repo),
        "git_commit": commit, "git_repo_dirty": 0, "git_exec_dirty": 0,
        "Q": Q, "x": 0.01, "beta": beta, "xmax": xmax, "neval": neval, "dipole_path": dipole, "cores": cores,
        "result": result, "error": result * 1e-3, **extra,
    }


def make_tree(base: Path) -> Dict[str, Path]:
    repo = base / "repo"
    old, new = make_repo(repo)
    a, b = base / "rootA", base / "rootB"

    (base / "shared.yaml").write_text(yaml.safe_dump(SHARED, sort_keys=False))
    (a / "database.yaml").parent.mkdir(parents=True)
    (a / "database.yaml").write_text(yaml.safe_dump({
        "include": ["../shared.yaml"],
        "rename": {"dipole": "dipole_path"},
        "columns": {"script_file": "info", "json": "info", "save_dir": "info", "checkpoint_path": "info"},
        "aliases": {"code": {"field": ["executable", "script_file"], "names": {
            "prog-T-py": {
                "match": [{"executable": "*/code/prog_T.py"},
                          {"script_file": "prog_T.py", "experiment": "!kcbk_*"}],
                "since": {"commit": new, "repo": str(repo)},
            },
            "prog-T-kcbk-py": {"match": {"script_file": "prog_T.py", "experiment": "kcbk_*"}},
            "prog-L-py": {"match": {"executable": "*/code/prog_L.py"}},
        }}},
    }, sort_keys=False))
    (b / "database.yaml").parent.mkdir(parents=True)
    (b / "database.yaml").write_text(yaml.safe_dump({
        "include": ["../shared.yaml"],
        "aliases": {"code": {"field": ["executable", "script_file"], "names": {
            "prog-T-py": {
                "match": [{"executable": "*/code/prog_T.py"},
                          {"script_file": "prog_T.py", "experiment": "!kcbk_*"}],
                "since": {"commit": new, "repo": str(repo)},
            },
        }}},
    }, sort_keys=False))

    T, L = "prog_T.py", "prog_L.py"

    def result_json(experiment: str, job_id: str, neval=None, beta=None, notes=False) -> str:
        """The run's result.json path; with neval and beta, its folder is created too."""
        folder = a / experiment / job_id
        if neval is not None:
            run_folder(folder, neval, beta, notes)
        return str(folder / "result.json")

    # A strong-scaling test of one point: three core counts, plus a failed attempt (no folder)
    write_experiment(a / "scaling", [
        run("100_A0_L1", T, new, repo, 2.0, 0.2, 1e8, "2026-12-02T10:00:00Z", 1.00, cores=8,
            json_file=result_json("scaling", "100_A0_L1", 1e8, 0.2, notes=True)),
        run("100_A0_L2", T, new, repo, 2.0, 0.2, 1e8, "2026-12-02T11:00:00Z", 1.01, cores=16,
            json_file=result_json("scaling", "100_A0_L2", 1e8, 0.2, notes=True)),
        run("100_A0_L3", T, new, repo, 2.0, 0.2, 1e8, "2026-12-02T12:00:00Z", 1.02, cores=32,
            json_file=result_json("scaling", "100_A0_L3", 1e8, 0.2, notes=True)),
        run("100_A0_L4", T, new, repo, 2.0, 0.2, 1e8, "2026-12-02T13:00:00Z", 9.99, cores=64, status="failed",
            json_file=result_json("scaling", "100_A0_L4")),
    ])
    shared = a / "betascan" / "shared"
    shared.mkdir(parents=True)
    (shared / "stray.txt").write_text("in a folder two runs claim\n")
    # A beta scan at neval 99999995 (equal to 1e8 within rtol), no beta = 0.3, a second
    # xmax at beta = 0.1, beta = 0.5 only from the old commit, and an L-code run
    write_experiment(a / "betascan", [
        run("200_A0_L1", T, new, repo, 2.0, 0.1, 99999995.0, "2026-12-01T10:00:00Z", 2.1, save_dir=str(shared)),
        run("200_A0_L2", T, new, repo, 2.0, 0.2, 99999995.0, "2026-12-01T10:00:00Z", 2.2),
        run("200_A0_L3", T, new, repo, 2.0, 0.4, 99999995.0, "2026-12-01T10:00:00Z", 2.4,
            json_file=result_json("betascan", "200_A0_L3", 99999995.0, 0.4)),
        run("200_A0_L4", T, new, repo, 2.0, 0.1, 99999995.0, "2026-12-01T10:00:00Z", 2.15, xmax=200.0,
            save_dir=str(shared)),
        run("200_A0_L5", T, old, repo, 2.0, 0.5, 99999995.0, "2026-12-01T10:00:00Z", 2.5),
        run("200_A0_L6", L, new, repo, 2.0, 0.2, 99999995.0, "2026-12-01T10:00:00Z", 3.2),
        run("200_A0_L7", T, new, repo, 2.0, 0.2, 99999995.0, "2026-12-01T10:00:00Z", 2.25, dipole="/dip/bks/0.dat"),
    ])
    # Higher precision: beta = 0.3 only at 4e8 and 1.6e9; beta = 0.4 at 4e8
    checkpoint = base / "elsewhere" / "ckpt_300.h5"
    checkpoint.parent.mkdir()
    checkpoint.write_bytes(b"\x89HDF")
    write_experiment(a / "highprec", [
        run("300_A0_L1", T, new, repo, 2.0, 0.3, 4e8, "2026-12-03T10:00:00Z", 3.3),
        run("300_A0_L2", T, new, repo, 2.0, 0.3, 1.6e9, "2026-12-03T11:00:00Z", 3.31,
            json_file=result_json("highprec", "300_A0_L2", 1.6e9, 0.3), checkpoint_path=str(checkpoint)),
        run("300_A0_L3", T, new, repo, 2.0, 0.4, 4e8, "2026-12-03T10:00:00Z", 3.4),
    ])
    # Old-style collector output: other column names, no status or run_end, the code
    # known only by its file name and the experiment name
    write_experiment(a / "kcbk_legacy", [
        {"job_id": "9001", "Q": 2.0, "x": 0.01, "beta": 0.2, "xmax": 160.0, "neval": 1e8,
         "dipole": "/dip/median.dat", "result": 4.2, "error": 0.004, "script_file": "prog_T.py",
         "git_commit": old[:8], "json": "/nonexistent/9001/result.json",
         "save_dir": str(run_folder(a / "kcbk_legacy" / "9001", 1e8, 0.2))},
    ])
    write_experiment(b / "other", [
        run("400_A0_L1", T, new, repo, 4.0, 0.2, 1e8, "2026-12-04T10:00:00Z", 5.2),
    ])

    (base / "global.yaml").write_text(yaml.safe_dump(
        {"roots": ["rootA", "rootB"], "output": "global.db"}, sort_keys=False))
    return {"base": base, "repo": repo, "rootA": a, "rootB": b, "global": base / "global.yaml",
            "old": old, "new": new}
