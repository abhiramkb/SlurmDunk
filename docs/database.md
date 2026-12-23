# Results databases

`collect` writes one `results.db` per experiment. A **root database** combines every experiment below a `result_database_path` folder (a *root*), and a **global database** combines several roots. You can query both from Python or Julia by code, dipole, kinematics and precision, wherever the runs came from: a scaling test, a beta scan, a high-precision rerun.

```
<root>/database.yaml            definitions: column roles, renames, aliases (you write this)
<root>/<experiment>/results.db  per experiment (slurmdunk collect)
<root>/results.db               root database   (slurmdunk db build <root>)
global.yaml + its output        global database (slurmdunk db build global.yaml)
```

## Building

```console
slurmdunk db build /scratch/project/diptrip_database            # writes <root>/results.db
slurmdunk db build /scratch/project/diptrip_database -o x.db    # or somewhere else
slurmdunk db build global.yaml                                  # rebuilds each root, then combines them
```

```yaml
# global.yaml: roots and output, relative to this file
roots: [diptrip_database, trip_database]
output: global.db
```

Every build reads all experiment databases again and replaces its output in one step. A reader never sees a half-written file.

## Definitions (`database.yaml`)

```yaml
include: [../db_definitions.yaml]      # shared definitions, merged; the same name defined two ways is an error
rename: {dipole: dipole_path, "chi2/dof": chi2_dof}    # or a list of {from, to, experiments: <globs>}
columns:
  Q: key
  beta: key
  x: key
  xmax: key
  Csq: key
  neval: {role: quality, better: higher, rtol: 1.0e-6}
  result: output
  error: output
  seed: info
  events_limit: info
aliases:
  code:                                  # becomes the column 'code'
    field: [executable, script_file]     # its value when no alias matches
    names:
      diptrip-sdaw-T-py:
        match:
          - {executable: ["*/xla_prototype/sf_nlo_sdaw_diptrip_T.py", "*/sf_codes/diptrip/sf_nlo_sdaw_diptrip_T.py"]}
          - {script_file: sf_nlo_sdaw_diptrip_T.py, experiment: [median_mvgam_balsd, sdaw]}
        since: {commit: 3baf7ed, repo: /projappl/.../nloddis}   # optional, see Identity
  dipole:
    field: dipole_path
    names:
      dipole-kcbk-nlo-pdgm-median: {match: {dipole_path: /projappl/.../KCBK_pd_MVgamma/bk_median.dat}}
```

### Column roles

| Role | Part of a run's identity? | Use |
|---|---|---|
| `key` | yes, matched exactly (floats within `rtol`, default 1e-9) | physics inputs: kinematics, parameters |
| `quality` | yes, with a direction: `better: higher` or `lower`, plus `rtol` | precision settings such as `neval` |
| `info` | no | cores, partition, duration, seed, paths |
| `output` | no | results |

SlurmDunk's own columns (`job_id`, `status`, `job_duration`, `run_end`, `executable`, the `git_*` columns, `json_file`) are `info`. Each alias kind is a `key`, and the fields it is built from become `info`. **Every other column must be declared:** the build fails and lists any column without a role, with the experiments that have it. That is deliberate: a missing key would silently merge runs that differ.

### Aliases

- Each alias **kind** becomes a column. It holds the alias name where a rule matches, or otherwise the first non-empty value among `field`.
- An alias matches a row when **any of its rules** matches.
- Within a rule, **every field must match**. A field takes a glob or a list of globs: the value must match one of the plain globs and none of the `!` globs, e.g. `[median_*, "!*_xla"]`.
- `experiment` and `root` can be matched like any other column. A row without the field never matches.
- A row that two aliases of the same kind match is a build error. Rows that no alias matches are listed in a warning.

Old databases (from the Code-Orchestrator collector) know a code only by its file name, so match them by `script_file` together with an explicit list of their experiments. Rules on `executable` then cover everything collected since.

### Artifacts

Artifacts are the files a run created: a VEGAS grid, a text summary, its result JSON. Every build records them.

```yaml
artifacts:
  run_dir: ["{json_dir}", "{save_dir}", "{exp_dir}/{job_id}"]   # optional; this is the default
  kinds:                        # optional labels by file-name glob; the first declared kind that matches wins
    vegas_grid: "grid_*.json"
    mcint: "result_mcint_*.txt"
    result: ["result.json", "result_neval_*.json"]
    checkpoint: "{out_path}"    # with '{column}' or a leading '/': files outside the run's folder
```

- **The run's folder** is the first `run_dir` template that names an existing folder.
  - Templates take any column as `{column}`, plus `{exp_dir}` (`<root>/<experiment>`), `{json_dir}` (the folder of `json_file`, or else of `json`), `{root}` and `{experiment}`.
  - A template whose placeholder is empty is skipped. Relative paths are taken from `{exp_dir}`.
  - The folder is stored in `runs.run_dir`.
- **A run** is (root, experiment, job_id). The rows of a run with several JSON files share its folder and files.
- **Every file directly in the folder** is recorded, labelled or not (kind NULL).
- **Special kinds:** a kind glob containing `{column}` or starting with `/` is filled in per run and globbed on its own. It records files the run wrote elsewhere, e.g. under a path given as an argument.
- **Shared folders:** a folder that several runs resolve to (an experiment folder, say) isn't a run folder. Those runs get none, with a warning.
- **Deleted files:** the build records the files present when it runs, so a file deleted later (e.g. by a `/scratch` cleanup) is gone after the next rebuild.

## Identity

- **`point_key`:** a hash of the alias columns and all key columns. Empty values are left out, numbers are rounded to 12 significant digits, and `705.0` and `705` are the same. Runs with the same `point_key` are the same physics point. They can still differ in quality (neval) and in anything `info`.
- **`superseded`:** 1 when the run's code alias has `since: {commit, repo}` and the run's `git_commit` doesn't descend from that commit. Use it to retire results from before a bug fix. A run without a commit is also marked superseded. `repo` may be left out when the runs record `git_repo`.
- **`run_time`:** when the run ended. It is taken from the first available of:
  1. `run_end` (recorded by `collect`);
  2. the modification time of the run's JSON file (`json_file` or `json`);
  3. the experiment database's modification time.

  `run_time_source` says which.

## Querying

### Python

```python
import slurmdunk.db as sddb

db = sddb.open("/scratch/project/global.db")
db.codes()                 # per code and commit: runs, superseded, first/last run, experiments
db.values("dipole")        # distinct values with counts
db.columns("key")          # columns and their roles

res = db.select(code="diptrip-sdaw-T-py", dipole="dipole-kcbk-nlo-pdgm-median",
                Q=2.0, x=0.01, beta=[0.2, 0.3, 0.4], neval=1e8)
res.rows          # list of dicts: every column, plus fallback and n_equivalent
res.missing       # requested points with no run
res.warnings      # QueryNote(kind, point, message): 'fallback', 'missing', 'varying'
res.to_pandas()   # needs pandas

db.artifacts(res, kind="vegas_grid")   # files of those runs: root, experiment, job_id, kind, path, size, mtime
```

### Julia

```julia
] dev /projappl/lappi/abhiram/SlurmDunk/julia/SlurmDunkDB

using SlurmDunkDB, DataFrames
db = Database("/scratch/project/global.db")
codes(db); values(db, "dipole"); columns_of(db, "key")
df = select(db; code="diptrip-sdaw-T-py", dipole="dipole-kcbk-nlo-pdgm-median",
            Q=2.0, x=0.01, beta=[0.2, 0.3, 0.4], neval=1e8)
metadata(df, "missing"); metadata(df, "warnings")
artifacts(db, df; kind="vegas_grid")   # a DataFrame, one row per file
```

A column name that isn't a valid keyword goes in a request instead: a dict in Python, a vector of `name => value` pairs in Julia.

`artifacts` takes the rows of a `select`, or any rows with `root`, `experiment` and `job_id`. It returns their runs' files in row order, then by path, each run's files once. `kind` limits them to one kind or a list of kinds.

### What `select` returns

1. **Requested points.** Key columns take a value or a list; the requested points are all combinations, with the last name varying fastest. Only completed runs that aren't superseded count, unless `include_superseded` is true.
2. **Quality** columns take one number, the minimum acceptable. A run within `rtol` of it is preferred. If there is none, the highest available is used, the row's `fallback` is true, and a warning names the point. Without a request, the highest is used.
3. **Equivalent runs.** Runs of a point at the chosen quality are equivalent whatever their cores, partition or seed. The most recent (`run_time`) is returned, and `n_equivalent` counts them.
4. **Unrequested key columns.** If one varies among the matches (two `xmax` values, or a dipole you didn't specify), each value gets its own row, with a `varying` warning.
5. **Missing points** are warned about and listed in `missing`.

The Python and Julia readers implement the same rules. `tests/db_conformance/cases.json` holds the cases both must pass, on the `root.db` and `global.db` next to it. After changing the build or `tests/db_fixture.py`, run `python3 tests/db_conformance/regenerate.py`.

## Tables, for plain SQL

| Table | Contents |
|---|---|
| `runs` | one row per run (per JSON file): `root`, `experiment`, alias columns, `point_key`, `superseded`, `run_time`, `run_time_source`, `run_dir`, then the experiments' own columns (untyped, values as collected) |
| `artifacts` | one row per file a run created: `root`, `experiment`, `job_id`, `kind` (NULL when unlabelled), `path`, `size`, `mtime` |
| `columns` | `name`, `role`, `better`, `rtol`, `source` (declared, builtin, alias, alias_field, added), `position` |
| `aliases` | `kind`, `name`, `fields`, `rules` (JSON), `since_commit`, `since_repo` |
| `sources` | the experiment databases read, with row counts and modification times |
| `meta` | `format`, `kind` (root or global), `built_at`, `slurmdunk_version`, `alias_kinds`, `roots`, `definitions` (files and sha256) |
