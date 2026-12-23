# SlurmDunk: review findings and redesign plan

Handover note, 19 December 2026. Summarises a code review of SlurmDunk (`SlurmDunk-main`), the problems found by running it, and the redesign agreed in discussion. Intended as `docs/redesign.md`, or as context for a new Claude Code session on the repository.

**State at review time:** all 161 tests pass. Scan, run, interrupt, resume and collect worked end to end with a toy physics program on simulated array tasks. Every flaw below was reproduced unless marked otherwise.

---

## 1. Design principles (author's input)

SlurmDunk is meant to stay **lightweight and accessible**. That rules out tools with a server and a steeper learning curve, such as HyperQueue. The redesign keeps these rules:

- No server or daemon, and nothing running between jobs.
- One config file, one `generate`, one `sbatch`.
- Python only on the login node; plain bash on compute nodes.
- Works with any command-line program unchanged (Julia, Fortran, C++, Python).
- Plain-text state on disk (config, plan, records) that a person can read.

Integrating HyperQueue is out of scope for the core. If it is ever added, it should be a strictly optional backend.

**Target users:** people with a working code and a table of parameter points, such as theorists and phenomenologists doing scans, fits and posterior propagation, students new to Slurm, users on clusters that allocate whole nodes (e.g. JUPITER), and small groups that want reproducibility without infrastructure.
**Not the target:** multi-step task graphs with branching, MPI across nodes, very short tasks in the millions, or adaptive ML hyperparameter searches.

---

## 2. Flaws found in the current code

Ordered by impact.

### 2.1 Scans hit a size ceiling at a few hundred outer points

Every outer combination is written into the generated script twice (`OUTER_ARGS` and `OUTER_DESCS`). With README-style paths this costs about **210 bytes per combination**:

| Outer combinations | Script size |
|---|---|
| 100 | 29.9 KB |
| 400 | 93.7 KB |
| 1000 | 221 KB, refused by `generate` |

`num_array_jobs` doesn't help, because all combinations are still written into the script. The built-in guard (120,000 bytes, with an error message citing 131,072) also looks site-specific: Slurm's documented default `max_script_size` is 4 MB.

### 2.2 Checkpoints depend on row position

Marker names are `A<idx>_L<line>_<hash>.done`, so identity includes position:

- Inserting one kinematic point at the **top** of the inner file reran all 4 points of an array task, 3 of which were already done.
- Inserting a sample at the top of the outer file regenerated the whole array.
- Extending any outer block except the first shifts the Cartesian-product indices.
- Only appending at the end is safe.

The hash already identifies the run uniquely, so the index in the name adds nothing except this fragility.

### 2.3 Silent differences between the config and the program's input

- **Numbers are rewritten.** JSON `4e8` reaches the program as `400000000.0`, which integer parsers reject. JSON `1e-6` becomes `1e-06`. In YAML (PyYAML, YAML 1.1 rules) `1e-6` stays a string but `1.0e-6` becomes a float. Converting a config between JSON and YAML therefore changes every hash and reruns everything. The README's "values are passed literally" is not accurate.
- **Transforms are rounded:** results are formatted with `.10g`, so `10^x` values are truncated to 10 significant digits.
- **`env_vars` values aren't quoted** (`export K=V`). `"-O3 -march=native"` was exported as just `-O3`, and `/path/with space/proj` was truncated. The error appears only as untagged stderr at the top of the log, and `bash -n` doesn't catch it.
- **Duplicate arguments pass validation.** The same name in `args` and in a loop is passed twice (`--Csq 915 --Csq 100`). Which value wins depends on the program's argument parser.
- **Float ranges include the stop value.** The step is added repeatedly (`curr += step`), so `range(0, 1, 0.1)` gave 11 values ending in `1.0`, and `range(1, 2, 0.2)` included `2.0`. Use `start + i*step` instead.
- **Single-letter names get one dash** (`Q` becomes `-Q`). This is documented, but easy to get wrong, and only the `--help` check catches it, which runs only with `--submit`.

### 2.4 The `--help` check crashes instead of reporting an error

`checks.validate_script_args` raises `RuntimeError` when the program exits non-zero on `--help` (tested with a script that rejects `--help`). The exception is never caught:

- The user gets a Python traceback instead of a one-line error.
- The timestamped snapshot folder is left behind, although the code intends to remove it on failure.
- Remaining configs in the same `generate` call don't run, since the exception aborts the loop (inferred, not tested).

Related: the check runs the program on the **login node** with a **30 s timeout**, which Julia's startup and precompilation can exceed. It also only runs with `--submit`, while the time check runs at every generation.

Fix: raise a dedicated `ConfigError`/`ArgCheckError`, catch it in `cli.py`, and print a clear message. Clean up the snapshot folder in a `finally`. Allow `--noargcheck` and a configurable timeout, and say explicitly when a program doesn't support `--help`.

### 2.5 `collect` produces unstable or lossy columns

- **Column names depend on values.** A JSON leaf is merged into the argument column only when the values are exactly equal. With a program writing `10**log10(t)`, the column `parameters.t` was filled only for rows where rounding changed the value. The column set should come from a fixed naming rule.
- **No stable per-point ID.** Every attempt at a point is its own row (`701_L5 interrupted`, then `702_L5 completed`), and nothing identifies the point across jobs. The indicator `L5` only works within one config. A `point_hash` column would make "latest successful attempt" a single query.
- **Argument strings are converted greedily:** `"007"` becomes `7`, and `"1d5"` becomes `100000.0`.
- **Metadata shares the program's output channel.** `Job started at:`, `Job duration:` and similar lines are written to `[ind_out]` together with the program's output. A program that prints such a line corrupts the record.
- If `slurm.error` is set, stderr goes to a different file, so patterns with `stream: err` never match (inferred from the code).

### 2.6 Gaps in what gets recorded

- `exec_dirty`/`repo_dirty` are recorded, but not the diff itself (or a hash of it), so dirty runs can't be reproduced.
- Not recorded: `module list`, the node hostname, resolved environment variables, and checksums of input data files (e.g. `bks/*.dat`, the kinematics table).
- Reasonable additions: a per-job record with the diff hash, `module list`, hostname, and `sha256` of each file the config refers to.

### 2.7 Architecture

These choices cause most of the issues above:

1. **The core logic is generated bash.** Templates are filled with `.replace("@@TOKEN@@", ...)` and `mode_builders.py` is about 1000 lines. The bash uses `eval`, process substitution, `wait -n -p` and associative arrays, which is the hardest part of the code to read and test. Positional arguments alone needed seven tokens, a sign the approach is at its limit. Writing the data into the script is the cause of 2.1.
2. **Run identity is a shell command string.** The checkpoint hash is taken over formatted, shell-quoted arguments, so identity depends on number formatting and quoting. This is the cause of 2.2 and part of 2.3.
3. **The log is the database.** Metadata is rebuilt by parsing tagged log lines with regex, so the log format is an unwritten protocol shared between the templates and `collect.py`. This is the cause of 2.5.
4. **Weak boundaries in Python:**
   - `sys.exit` is called inside library functions (`validate_config`, `generate_slurm_script`, `collect_results`), which makes error handling inconsistent; see 2.4.
   - Context is passed around in an untyped `ctx` dict.
   - `setup_experiment_directories` changes the validated `slurm.output` in place.
   - Modes are integers 0, 1 and 2, and single-run mode has its own copy of the run, timing and checkpoint block instead of using `run_inner_task`.
5. **Features have been patched on rather than refactored in:**
   - The range expansion is duplicated (`_evaluate_inner_loop` and `_evaluate_outer_block`).
   - There is unused code: `determine_loop_q`; the range branch for inner loops, which the schema doesn't allow; and `TabularInnerLoop.migrate_legacy_inner_loop`, which inspects the wrong dictionary.
   - Indentation is inconsistent (2 versus 4 spaces) and type hints are partial.

### 2.8 Housekeeping

- An unused `<jobid>/` folder is created per job (`SAVE_DIR`), while the per-run `<jobid>_<run>/` folder the program writes to is **not** created; the program has to do it. The README's layout calls `<job_id>_<indicator>/` "`$SAVE_DIR`", which is wrong.
- Snapshot folders (`<timestamp>/`) sit beside per-run result folders.
- There are three READMEs. The opening of `README_proper.md` explains the motivation best and would make a good front page, with `README.md` as the reference manual. The current README reads partly as a changelog ("byte-identical to before").
- `eval` on user transforms with `__builtins__: None` can be escaped. That's acceptable for your own configs, but worth noting if configs ever come from others.

### 2.9 What works well (keep these)

- Resume based on exit code 0, with checks at generation time and at run time that agree, and checkpoint names pinned by tests.
- Refusing to generate while jobs from the same config are queued; checking `time` against the partition; checking the script's syntax.
- Packing (`num_array_jobs`) and concurrency (`multithreading_level`) with per-run core pinning, and output kept in one block per run. **SIGTERM tested:** finished runs were logged and checkpointed, in-flight runs were flushed under `[PARTIAL]` and collected as `interrupted`, and the rerun picked up exactly those points.
- Collection that works for any program through tagged logs, plus per-run git provenance.
- Pydantic validation with tagged loop types and config-relative paths; comments that explain why; tests that execute the generated bash.

---

## 3. Redesign

Three changes fix 2.1, 2.2, 2.3 and 2.5 at once, without adding dependencies:

1. Python writes a **plan**: a header plus chunk files of parameter values.
2. A **fixed runner script**, shipped with the package, executes a chunk. The generated sbatch script shrinks to the `#SBATCH` header plus one call to the runner.
3. The runner writes **one JSON record per run**, which serves as both the checkpoint and the metadata. `collect` reads these records instead of parsing logs.

### 3.1 Plan layout

```
db/<experiment>/plans/<timestamp>/   # one plan per generate; also the snapshot
├── config.yaml                      # copy of the config
├── plan.json                        # header: what is shared by all runs
├── columns.sh                       # bash form of the column flags (no jq needed)
└── points/
    ├── chunk_0000.tsv               # one line per run
    └── ...
```

### 3.2 `plan.json`

**Author's input:** the header stores the argument names and flags once, and the chunk files store only values. There's no need to store the command string the runner will build. This is better than the first proposal (which stored both `argv` and `params` per line):

- One source of truth: no `argv` and `params` that could drift apart.
- No `eval`: the runner builds an array.
- Collect reads chunks directly as a typed table.
- Smaller files, and plans that read as a table.

```json
{
  "format": 1,
  "experiment": "scan",
  "created": "2026-12-19T12:24:03+02:00",
  "interpreter": "julia",
  "executable": "/projappl/lappi/abhiram/nlodis/main.jl",
  "fixed_argv": ["--neval", "400000000", "--tol", "1e-6"],
  "tracking": {"--json": "{run_dir}/result.json"},
  "env_vars": {"JULIA_NUM_THREADS": "$SLURM_CPUS_PER_TASK"},
  "columns": [
    {"name": "dipole_path", "flag": "--dipole_path", "type": "str"},
    {"name": "Csq",         "flag": "--Csq",         "type": "float"},
    {"name": "Q",           "flag": "--Q",           "type": "float"},
    {"name": "x",           "flag": "--x",           "type": "float"}
  ],
  "n_points": 5100,
  "chunk_size": 50,
  "n_chunks": 102
}
```

Column kinds beyond plain flags:

- `"kind": "switch"`: a flag without a value. The runner adds the flag when the value is true and nothing otherwise.
- `"position": n` instead of `"flag"`: a positional argument.

### 3.3 Chunk files

Tab-separated columns: `hash`, `label`, then one value per column in header order.

```
9f2c41e0a7b3	A0_L1	/data/bks/0.dat	100	1.0	0.001
3b8d07c2e915	A0_L2	/data/bks/0.dat	100	2.0	0.01
```

- `hash`: the run's identity (checkpoint, output folder, grouping key for attempts). Computed in Python and only read by bash.
- `label`: the familiar `A0_L1` form, kept for readable logs only.
- Values are stored **after templates are filled in** (`/data/bks/0.dat`, not `0`), so the file holds exactly what the program receives. `{run_dir}` in the tracking arguments is the only template the runner fills, because it depends on the hash.

**Trap (verified):** bash treats tab as whitespace when splitting, so two tabs in a row merge into one. An empty value disappears and every later value shifts one column left, so `x` would silently receive `Csq`'s value. Choose one:

1. Keep tabs and have `generate` **reject empty values**. Empty arguments are rare and the files stay readable. **Recommended.**
2. Use `\x1f` (ASCII unit separator), which keeps empty fields but is harder to read.

Either way, `generate` must reject tabs and newlines inside values.

### 3.4 Identity and number formatting

```python
canon = json.dumps({"exec": exec_path, "interp": interp,
                    "args": sorted(fixed + varying)},     # (name, value-string) pairs
                   separators=(",", ":"), sort_keys=True)
point_hash = hashlib.sha256(canon.encode()).hexdigest()[:12]
```

- No line numbers or array positions, so inserting, reordering or appending points never invalidates finished work.
- Floats use `repr` (the shortest string that reads back as the same number), not `.10g`. Integers stay integers.
- If you want literal text such as `4e8`, quote it in the config so it passes through as a string. Consider warning when a JSON float is a whole number and the argument looks like a count.
- Twelve hex characters give about 2.8 × 10¹⁴ values, so collisions are negligible.
- For multi-step pipelines (section 5), the hash also includes the hashes of the upstream step runs.

### 3.5 Runner sketch (tested)

```bash
#!/bin/bash
PLAN=$1; CHUNK=$2; INTERP=$3; EXEC=$4; EXP_DIR=$5
source "$PLAN/columns.sh"      # FIXED_ARGV=(...)  FLAGS=(...)

# Finished points: read once from the per-element record files
declare -A DONE=()
for f in "$EXP_DIR"/records/*.jsonl; do
  [[ -e $f ]] || continue
  while IFS= read -r line; do
    [[ $line == *'"status":"completed"'* ]] || continue
    h=${line#*\"hash\":\"}; DONE[${h%%\"*}]=1
  done < "$f"
done

REC="$EXP_DIR/records/${SLURM_ARRAY_JOB_ID:-local}_${CHUNK}.jsonl"   # one writer per file
mkdir -p "${REC%/*}"

while IFS=$'\t' read -r -a v; do
  hash=${v[0]} label=${v[1]}
  [[ -n ${DONE[$hash]:-} ]] && continue
  args=("${FIXED_ARGV[@]}")
  for i in "${!FLAGS[@]}"; do args+=("${FLAGS[i]}" "${v[i+2]}"); done
  run_dir="$EXP_DIR/runs/$hash"; mkdir -p "$run_dir"
  t0=$(date +%s.%N)
  $INTERP "$EXEC" "${args[@]}" --json "$run_dir/result.json"; rc=$?
  t1=$(date +%s.%N)
  status=$([[ $rc -eq 0 ]] && echo completed || echo failed)
  printf '{"hash":"%s","label":"%s","status":"%s","exit_code":%d,"start":%s,"end":%s}\n' \
    "$hash" "$label" "$status" "$rc" "$t0" "$t1" >> "$REC"
done < "$PLAN/points/chunk_$(printf %04d "$CHUNK").tsv"
```

Tested on a two-line chunk: values with spaces, `$HOME` and quotes reached the program literally, and a second pass skipped both finished runs. The real runner still needs these parts from the current templates:

- Preamble and environment variables, quoted correctly this time.
- Concurrency with core pinning (`multithreading_level`).
- SIGTERM handling and partial-output flushing.
- Output tagging for human-readable logs.
- Writing records only after a run has finished.
- Git and provenance fields, either per run or once per job (see 3.8).

### 3.6 Records and collect

- Each array element appends to its own `records/<arrayjob>_<chunk>.jsonl`, so there's no locking. A record holds `hash`, `label`, `status`, `exit_code`, timing, `job_id`/`array_task`, node, and provenance (or a pointer to the per-job provenance record).
- `generate` reads all records to decide which chunks still contain unfinished hashes, and submits only those.
- `collect` joins records with the chunk tables on `hash`. It gets typed parameter columns from the header without parsing logs, and grouping attempts is a group-by on `hash`. Patterns are still applied to each run's log for programs that only print results. JSON results are flattened with a **fixed** naming rule (e.g. always `json.<path>`).
- Logs become for people only. Keep tags in them, but they no longer carry data.

### 3.7 Scaling to larger scans

| Design | Comfortable range | Limited by |
|---|---|---|
| Current | ~500 outer combinations | Script size |
| Plan + fixed runner, split before submission | 10⁴–10⁵ runs | Slurm job limits, uneven runtimes |
| + chunk claiming + JSONL records | 10⁵–10⁶ runs | Filesystem throughput, per-run overhead |
| Very short tasks, or many nodes in one allocation | n/a | Better served by HyperQueue |

These are design estimates, not measurements on Lustre. In practice compute budget runs out first: 10⁵ runs × 10 min × 4 cores ≈ 70,000 core-hours.

- **Load balancing without a server (chunk claiming):** each array element claims the next unclaimed chunk with `mkdir claims/<chunk>`, which succeeds for exactly one process. Claims left by killed jobs are released by the next `generate`, which knows what finished.
- **File count:** JSONL records per array element replace per-run marker files. Per-run output folders stay optional, because millions of small files hit project file-count quotas.
- **Per-run overhead:** about 25 ms of git checks plus small subprocesses per run. Offer "record provenance once per job" for short runs.
- **Plan size:** about 300 bytes per line with README-style paths (less now that flags live in the header), so 51,000 runs give roughly 15 MB across 1000 chunk files, and each array element reads only its own chunk. Expanding every run is simpler than storing the outer and inner tables separately, so start there.

### 3.8 Python-side cleanup during the redesign

- Library functions raise exceptions; only `cli.py` prints messages and exits.
- Replace the `ctx` dict with a typed dataclass, and stop changing validated models in place.
- Treat single-run mode as an inner loop with one point, so there is a single execution path.
- Remove the dead code from 2.7, and write the range expansion once using `start + i*step`.
- Validation: reject duplicate argument names across `args` and loops, and reject empty values, tabs and newlines; quote `env_vars` values.

### 3.9 Migrating existing checkpoints

Write a one-time `slurmdunk migrate` command. For each existing `A<idx>_L<line>_<oldhash>.done` marker, rebuild the point from the config that produced it (stored in the snapshot folder), compute the new content hash, and write a `completed` record. Until then, have the runner also accept old-style markers, so running campaigns aren't restarted.

---

## 4. Order of work

Each step is useful on its own and keeps the no-server promise.

1. **Quick fixes on the current code** (small and testable; add a regression test for each):
   - Catch the `--help` check error and clean up the snapshot folder (2.4).
   - Quote `env_vars`, reject duplicate arguments, fix float ranges (2.3).
   - Make collect column naming deterministic and add a `point_hash` column (2.5).
2. **Plan + fixed runner script** (3.1–3.5), which removes the size ceiling.
3. **Content-hash identity + JSONL records** (3.4, 3.6), which fixes resuming after edits and the file count. Includes migration (3.9).
4. **Chunk claiming** (3.7), which adds load balancing across array elements.
5. **Multi-step pipelines** (section 5).

---

## 5. Multi-step pipelines (planned extension)

Each step runs at the level of the loops it depends on, and Slurm's own job dependencies handle the ordering, so no server is needed. Example for NLO DIS fits:

```yaml
steps:
  - name: evolve
    executable: code/bk_evolve.jl
    loops: [outer]                 # once per posterior sample
    args: {out: "{step_dir}/bk.dat"}
    slurm: {time: "02:00:00", cpus-per-task: 32}

  - name: xsec
    executable: code/dis_nlo.jl
    loops: [outer, inner]          # once per (sample, kinematic point)
    needs: evolve
    args: {bk_file: "{steps.evolve.dir}/bk.dat"}

  - name: chi2
    executable: code/chi2.py
    loops: []                      # once, after everything
    needs: xsec
    args: {results: "{experiment_dir}/records"}
```

- **evolve → xsec:** both arrays are indexed by outer combination, so `--dependency=aftercorr:<jobid>` starts element *k* of the cross-section array as soon as sample *k*'s evolution succeeds.
- **xsec → chi2:** `--dependency=afterok:<jobid>`, or `afterany` if a χ² over partial results is acceptable.
- Add `--kill-on-invalid-dep=yes`, so that jobs whose upstream step failed don't stay pending forever.
- **Chained identity:** a step's hash includes the hashes of the step runs it needs. Changing a cross-section setting reruns only `xsec`; changing the BK initial condition reruns both.
- **Resuming per step:** `generate` checks each step's records and submits only what's missing. A step whose upstream is already done is submitted without a dependency.
- **Outputs:** each step run gets a predictable folder (`{step_dir}`), created by SlurmDunk. Later steps refer to earlier outputs by template. Collect gets a `step` column.
- This replaces today's separate BK pre-computation (the `/data/bks/{val}.dat` template).
- **Where to stop:** linear chains at different loop levels plus a final reduce step. Branching on results, steps whose run count depends on earlier output, retry policies or general task graphs belong in Snakemake or row; say so in the docs.

---

## 6. Positioning against other tools

| | SlurmDunk | signac-flow / row | Hydra + submitit | HyperQueue |
|---|---|---|---|---|
| Main job | Config → sbatch script → results database | Parameter workspace + workflow | Config composition + sweeps (Python) | Spreads many tasks over a few allocations |
| Any CLI program unchanged | Yes | Yes (row) | Needs a Python wrapper | Yes |
| Parameter expansion (tables, transforms, products) | Built in | You write it | Grid over CLI overrides | No |
| Packing runs onto nodes | Single node, split before submission | Fixed groups | One array task per run | Dynamic, multi-node |
| Resume | Marker files (hash-based after the redesign) | Hash of parameters | Not by default | Journal file |
| Provenance / collection | Git per run; SQLite/CSV | Per-point folders + documents | Saved config per run | None |
| Infrastructure | None | CLI | Python | A server process + workers |

- signac-flow is in maintenance mode; **row** (Rust CLI, `workflow.toml`) is its successor and the closest competitor. It uses content-hashed parameter folders, avoids duplicate submissions, picks partitions automatically, and ships configs for many clusters.
- HyperQueue is available on Roihu (CSC module `hyperqueue`, with the `sbatch-hq` wrapper). Its server can run inside the batch job, so the honest contrast is "learning a second scheduler versus not having to", rather than server versus no server.
- **One-line pitch:** *"You have a code and a table of parameters; SlurmDunk turns them into a resumable Slurm scan and a results database, with nothing to install on the cluster beyond Python on the login node."*

---

## 7. Open decisions

- Tab-separated with empty values rejected (recommended) versus `\x1f`-separated chunks.
- Record git and provenance per run, per job, or configurable.
- Default `chunk_size`, and whether to add chunk claiming from the start or later.
- Keep the 120 KB guard until the plan-based runner lands, or make it configurable now (Slurm's default `max_script_size` is 4 MB; check `scontrol show config | grep -i max_script_size` on Roihu).
- Name and scope of the migration command.

---

## 8. Corrections and additions (code check, 22 December 2026)

Checked against the repository at 8d7c9de, which is one commit newer than the review: it adds `slurm.run_local` (work in progress), which this note doesn't cover. All 161 tests pass there. The float range ending in `1.0`, the unquoted `env_vars` and the uncaught `RuntimeError` in the `--help` check are confirmed in the code.

1. **Roihu's script limit is 128 KB.** Roihu sets `max_script_size=131072` in `SchedulerParameters` explicitly, so the 120 KB guard is correct here and the 4 MB default in 2.1 and section 7 doesn't apply. The size ceiling is real on Roihu, which makes the plan files more urgent. Roihu also has `MaxArraySize=1001`.
2. **The checkpoint hash doesn't depend on position; the marker's file name does.** The md5 is taken over the command-line signature only (`checkpoint_signature` in `checkpoint_utils.py`). Position enters only through the `A<idx>_L<line>_` prefix of the `.done` file name (`checkpoint_utils.py:78` and the bash loop templates).
   - Looking markers up by hash alone fixes 2.2 now, without touching existing checkpoints.
   - If the redesign keeps the same signature string as the identity, no `migrate` command (3.9) is needed.
   - The canonical hash of 3.4 is also insensitive to the order and formatting of arguments, but it needs the migration.
3. **Read config values as literal text.** Instead of asking users to quote `4e8`, load scalars as the text written in the config (`yaml.BaseLoader`, `json.load(parse_float=str, parse_int=str)`), and convert to numbers only where numbers are needed (range bounds, transforms). The program then receives exactly what was typed. This fixes `4e8` → `400000000.0`, `1e-6` → `1e-06` and the JSON/YAML differences together. Real configs are affected: `neval: 99999995.0` appears in the nloddis dip-trip configs.
4. **Quote `env_vars` with double quotes, not single** (`generate.py:238`). Configs rely on `$SLURM_CPUS_PER_TASK` and `$MULTITHREADING_LEVEL` being expanded, and the `plan.json` example in 3.2 does too.
5. **The runner's scan of finished points won't scale as sketched.** In 3.5 every array element reads every record file of the experiment; with ~1000 elements that is on the order of 10⁶ file opens on Lustre per submission. `generate` already writes a plan of only the unfinished points, so the runner only needs the records of its own plan and chunk (for requeues and resubmissions of the same plan).
6. **Bash version.** The concurrent driver uses `wait -n -p` (`mode_builders.py:232`), which needs bash ≥ 5.1. The README lists this under Requirements and the tests skip on older bash, but the generated script itself doesn't check. Roihu has 5.1.8, but RHEL 8 and SLES 15 systems (e.g. LUMI) ship bash 4.4. The new runner should either avoid `-p` or check `BASH_VERSINFO` up front.
7. **Pipelines (section 5) and chunk claiming (3.7) conflict.** `aftercorr` needs element *k* of both arrays to be the same sample; claiming assigns chunks dynamically, and resumes and packing already make the indices sparse. Leave pipelines out of the plan for now, or limit them to `afterok` between whole steps.
8. **The hash in 3.4 leaves out `execution.flags`** (the interpreter's own flags), which today's signature includes.
9. **`run_local` fits the fixed runner directly:** a local run loops the runner over the chunks. Better to finish it there than in the generated script.

**Order of work, adjusted:**

1. Fixes that survive the rewrite:
   - catch the `--help` check error and clean up the snapshot folder;
   - double-quote `env_vars`; reject duplicate arguments; fix float ranges;
   - look up checkpoints by hash only.

   Skip the `collect` fixes on the old code, since `collect` is rewritten around the records.
2. Plan, runner and records together: the runner needs a record format from its first version.
3. Chunk claiming later; pipelines out of scope for now.

**Open decisions added:**

- Keep the old md5 signature as the identity (no migration), or switch to the canonical hash (needs `migrate`).
- Literal-text config values.
- Bash or stdlib-only Python for the runner. "Plain bash on compute nodes" keeps the hardest parts in bash: concurrency, signals, and escaping text for the JSON records.
- Whether to drop the paused MPI/multi-node assessment, now that multi-node MPI is out of scope.
