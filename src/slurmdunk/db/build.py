"""Builds the root and global results databases.

A root is a result_database_path folder: experiments below it each have their own
results.db (written by 'collect', or by the older Code-Orchestrator collector). The
root database <root>/results.db holds all their rows in one table, with every column
given a role and every row an identity (point_key), as database.yaml says. A global
database combines the root databases of several roots.

Everything is rebuilt each time and the file is replaced atomically, so a reader never
sees a half-written database.
"""
import fnmatch
import glob
import hashlib
import json
import math
import os
import sqlite3
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from .. import __version__
from ..collect import BUILTIN_COLUMNS, convert_auto
from .definitions import (
    ADDED_COLUMNS, DEFAULT_RTOL, RESERVED_NAMES, DefinitionError, Definitions, alias_rows, file_digests,
    is_special_glob, load_definitions, load_global, text_of,
)

FORMAT_VERSION = 1
DEFINITIONS_FILE = "database.yaml"
DB_NAME = "results.db"


class BuildError(ValueError):
    """The experiment databases don't fit the definitions; the message says how."""


@dataclass
class ColumnInfo:
    role: str
    better: Optional[str] = None
    rtol: Optional[float] = None
    source: str = "declared"   # declared | builtin | alias | alias_field | added
    position: int = 0          # declaration order; quality columns are compared in it

    def same_meaning(self, other: "ColumnInfo") -> bool:
        return (self.role, self.better, self.rtol) == (other.role, other.better, other.rtol)


@dataclass
class Built:
    """A built database before (or after) it is written."""
    kind: str                               # 'root' or 'global'
    columns: List[str]                      # the runs table's columns, in order
    rows: List[Dict[str, Any]]
    roles: Dict[str, ColumnInfo]
    alias_kinds: List[str]
    aliases: List[Tuple]                    # rows of the aliases table
    sources: List[Tuple]                    # (root, experiment, path, rows, mtime)
    definitions: List[Dict[str, str]]       # definitions files read, with their sha256
    roots: List[str]
    artifacts: List[Tuple] = field(default_factory=list)  # (root, experiment, job_id, kind, path, size, mtime)
    output: Optional[Path] = None
    messages: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


# =========================================================================
# Identity
# =========================================================================

def canonical_value(value: Any) -> Any:
    """The form a key value takes in point_key.

    Numbers written as text count as numbers, floats are rounded to 12 significant
    digits (so 0.1 + 0.2 and 0.3 agree) and integral floats become ints (705.0 is 705).
    """
    if isinstance(value, str):
        converted = convert_auto(value)
        if isinstance(converted, str):
            return value
        value = converted
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return repr(value)
        rounded = float(f"{value:.12g}")
        if rounded.is_integer() and abs(rounded) < 2 ** 53:
            return int(rounded)
        return rounded
    return str(value)


def point_key(row: Dict[str, Any], key_columns: Iterable[str]) -> str:
    """12 hex digits of sha256 over the row's key values (empty ones left out, so a key
    column that other experiments add doesn't change this row's identity)."""
    canon = {c: canonical_value(row[c]) for c in key_columns if row.get(c) is not None}
    text = json.dumps(canon, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# =========================================================================
# Git ancestry for 'since'
# =========================================================================

class _Ancestry:
    """Answers 'does commit descend from since?' with git, caching every answer."""

    def __init__(self) -> None:
        self.cache: Dict[Tuple[str, str, str], bool] = {}
        self.checked: Set[Tuple[str, str]] = set()

    def _git(self, repo: str, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise BuildError(f"can't run git in '{repo}': {e}") from None

    def _exists(self, repo: str, commit: str) -> bool:
        if (repo, commit) in self.checked:
            return True
        ok = self._git(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0
        if ok:
            self.checked.add((repo, commit))
        return ok

    def descends(self, repo: str, since: str, commit: str, alias: str) -> bool:
        key = (repo, since, commit)
        if key not in self.cache:
            if not Path(repo).is_dir():
                raise BuildError(f"alias '{alias}': repository '{repo}' not found")
            if not self._exists(repo, since):
                raise BuildError(f"alias '{alias}': since commit '{since}' not found in '{repo}'")
            if not self._exists(repo, commit):
                raise BuildError(
                    f"alias '{alias}': a run's commit '{commit}' is not in '{repo}'; 'since' needs "
                    "the repository that the run's commit belongs to"
                )
            result = self._git(repo, "merge-base", "--is-ancestor", since, commit)
            if result.returncode not in (0, 1):
                raise BuildError(f"alias '{alias}': git merge-base failed in '{repo}': {result.stderr.strip()}")
            self.cache[key] = result.returncode == 0
        return self.cache[key]


# =========================================================================
# Root database
# =========================================================================

def _read_experiment(db_path: Path, experiment: str, defs: Definitions) -> Tuple[List[str], List[Dict[str, Any]]]:
    conn = _read_only(db_path)
    try:
        has_runs = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone()
        if not has_runs:
            return [], []
        cur = conn.execute("SELECT * FROM runs")
        columns = [d[0] for d in cur.description]
        rows = [dict(zip(columns, r)) for r in cur.fetchall()]
    finally:
        conn.close()

    for rename in defs.rename:
        if rename.old in columns and rename.applies_to(experiment):
            if rename.new in columns:
                raise BuildError(
                    f"experiment '{experiment}' has both '{rename.old}' and '{rename.new}', so '{rename.old}' "
                    f"can't be renamed to '{rename.new}'; limit the rename with 'experiments:'"
                )
            columns[columns.index(rename.old)] = rename.new
            for row in rows:
                row[rename.new] = row.pop(rename.old)
    return columns, rows


def _assign_roles(
    defs: Definitions, data_columns: List[str], column_experiments: Dict[str, Set[str]], root: Path,
) -> Dict[str, ColumnInfo]:
    roles: Dict[str, ColumnInfo] = {}
    declared_order = {name: i for i, name in enumerate(defs.columns)}
    alias_fields = {f for spec in defs.aliases.values() for f in spec.field}

    for name in ADDED_COLUMNS:
        roles[name] = ColumnInfo("info", source="added")
    for i, kind in enumerate(defs.aliases):
        roles[kind] = ColumnInfo("key", source="alias", position=i)

    undeclared = []
    for name in data_columns:
        spec = defs.columns.get(name)
        if name in alias_fields:
            roles[name] = ColumnInfo("info", source="alias_field")
        elif spec is not None:
            roles[name] = ColumnInfo(spec.role, spec.better, spec.effective_rtol(), "declared", declared_order[name])
        elif name in BUILTIN_COLUMNS:
            roles[name] = ColumnInfo("info", source="builtin")
        else:
            undeclared.append(name)

    if undeclared:
        where = root / DEFINITIONS_FILE
        lines = [f"{len(undeclared)} column(s) have no role; declare them under 'columns' in '{where}' "
                 "(or a file it includes) as key, quality, info or output:"]
        for name in undeclared:
            exps = sorted(column_experiments[name])
            shown = ", ".join(exps[:4]) + (f", ... ({len(exps)} experiments)" if len(exps) > 4 else "")
            lines.append(f"  {name}  ({shown})")
        raise BuildError("\n".join(lines))
    return roles


def _apply_aliases(built_rows: List[Dict[str, Any]], defs: Definitions, built: Built) -> None:
    """Fills each alias kind's column, failing on rows that two aliases of a kind match."""
    for kind, spec in defs.aliases.items():
        # The decision depends only on the fields the rules look at, so it is made once
        # per distinct combination of those values rather than once per row.
        fields = sorted({f for alias in spec.names.values() for rule in alias.match for f in rule})
        decided: Dict[Tuple, List[str]] = {}
        ambiguous: List[str] = []
        unaliased: Counter = Counter()
        used: Counter = Counter()
        for row in built_rows:
            signature = tuple(text_of(row[f]) if row.get(f) is not None else None for f in fields)
            names = decided.get(signature)
            if names is None:
                names = decided[signature] = [n for n, a in spec.names.items() if a.matches(row)]
                if len(names) > 1:
                    ambiguous.append(
                        f"  {', '.join(names)}  (e.g. experiment '{row['experiment']}', job_id "
                        f"'{row.get('job_id')}')"
                    )
            if names:
                row[kind] = names[0]
                used[names[0]] += 1
            else:
                raw = next((row[f] for f in spec.field if row.get(f) not in (None, "")), None)
                row[kind] = text_of(raw) if raw is not None else None
                unaliased[row[kind]] += 1
        if ambiguous:
            raise BuildError(f"rows match more than one '{kind}' alias:\n" + "\n".join(ambiguous[:10]))
        if used:
            built.messages.append(f"{kind}: " + ", ".join(f"{n} ({c})" for n, c in sorted(used.items())))
        if unaliased:
            total = sum(unaliased.values())
            common = ", ".join(f"{v} ({c})" for v, c in unaliased.most_common(5))
            more = f", ... ({len(unaliased)} distinct)" if len(unaliased) > 5 else ""
            built.warnings.append(f"{kind}: {total} row(s) have no alias: {common}{more}")


def _apply_since(rows: List[Dict[str, Any]], defs: Definitions, built: Built) -> None:
    ancestry = _Ancestry()
    no_commit: Counter = Counter()
    superseded: Counter = Counter()
    for row in rows:
        row["superseded"] = 0
        for kind, spec in defs.aliases.items():
            alias = spec.names.get(row.get(kind))
            if alias is None or alias.since is None:
                continue
            commit = row.get("git_commit")
            repo = str(alias.since.repo) if alias.since.repo else row.get("git_repo")
            if not commit or not repo:
                row["superseded"] = 1
                no_commit[row[kind]] += 1
            elif not ancestry.descends(str(repo), alias.since.commit, str(commit), row[kind]):
                row["superseded"] = 1
                superseded[row[kind]] += 1
    for name, n in sorted(superseded.items()):
        built.messages.append(f"{name}: {n} row(s) from before its 'since' commit marked superseded")
    for name, n in sorted(no_commit.items()):
        built.warnings.append(
            f"{name}: {n} row(s) have no git commit (or repository) to compare with 'since'; marked superseded"
        )


def _apply_run_time(rows: List[Dict[str, Any]], db_mtimes: Dict[str, float]) -> None:
    for row in rows:
        if row.get("run_end"):
            row["run_time"], row["run_time_source"] = row["run_end"], "run_end"
            continue
        for column in ("json_file", "json"):
            path = row.get(column)
            if isinstance(path, str) and path:
                try:
                    row["run_time"] = _utc(os.stat(path).st_mtime)
                    row["run_time_source"] = "json_mtime"
                    break
                except OSError:
                    pass
        else:
            row["run_time"], row["run_time_source"] = _utc(db_mtimes[row["experiment"]]), "db_mtime"


# =========================================================================
# Artifacts: the files runs created
# =========================================================================

class _Strict(dict):
    def __missing__(self, key):
        raise KeyError(key)


def _fill(template: str, row: Dict[str, Any], exp_dir: str) -> Optional[str]:
    """A template with the row's values put in, as an absolute path (relative ones are
    read from the experiment folder); None when a placeholder has no value."""
    values = {k: text_of(v) for k, v in row.items() if v not in (None, "") and isinstance(k, str)}
    values.update(exp_dir=exp_dir, root=str(row["root"]), experiment=str(row["experiment"]))
    for column in ("json_file", "json"):
        path = row.get(column)
        if isinstance(path, str) and path:
            values["json_dir"] = os.path.dirname(path) or "."
            break
    try:
        text = template.format_map(_Strict(values))
    except (KeyError, IndexError, ValueError, AttributeError):
        return None
    return os.path.normpath(os.path.join(exp_dir, text))


def _file_entry(kind: Optional[str], stat: os.stat_result) -> Tuple:
    return (kind, stat.st_size, _utc(stat.st_mtime))


def _apply_artifacts(rows: List[Dict[str, Any]], defs: Definitions, built: Built) -> None:
    """Sets each row's run_dir and records the files of every run.

    A run is (root, experiment, job_id); the rows of a run with several JSON files share
    its folder and files. A folder that more than one run resolves to is not a run folder
    (an experiment folder, say), so none of those runs get it.
    """
    spec = defs.artifacts
    templates = spec.run_dir_templates()
    plain = [(kind, [g for g in globs if not is_special_glob(g)]) for kind, globs in spec.kinds.items()]
    special = [(kind, [g for g in globs if is_special_glob(g)]) for kind, globs in spec.kinds.items()]
    special = [(k, gs) for k, gs in special if gs]

    runs: Dict[Tuple, List[Dict[str, Any]]] = {}
    for row in rows:
        row["run_dir"] = None
        if row.get("job_id") is not None:
            runs.setdefault((row["root"], row["experiment"], str(row["job_id"])), []).append(row)

    folder_of: Dict[Tuple, str] = {}
    for key, members in runs.items():
        exp_dir = str(Path(key[0]) / key[1])
        for template in templates:
            path = _fill(template, members[0], exp_dir)
            if path and os.path.isdir(path):
                folder_of[key] = path
                break

    claims = Counter(folder_of.values())
    shared = sorted(f for f, n in claims.items() if n > 1)
    for key in [k for k, f in folder_of.items() if claims[f] > 1]:
        del folder_of[key]

    kinds_seen: Counter = Counter()
    unlabelled: List[str] = []
    for key, members in runs.items():
        files: Dict[str, Tuple] = {}
        folder = folder_of.get(key)
        if folder is not None:
            for row in members:
                row["run_dir"] = folder
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not entry.is_file():
                        continue
                    kind = next((k for k, globs in plain if any(fnmatch.fnmatchcase(entry.name, g) for g in globs)),
                                None)
                    files[entry.path] = _file_entry(kind, entry.stat())
        exp_dir = str(Path(key[0]) / key[1])
        for kind, globs in special:
            for g in globs:
                pattern = _fill(g, members[0], exp_dir)
                if pattern is None:
                    continue
                for path in glob.glob(pattern):
                    if os.path.isfile(path):
                        files[os.path.normpath(path)] = _file_entry(kind, os.stat(path))
        for path in sorted(files):
            kind, size, mtime = files[path]
            built.artifacts.append((key[0], key[1], key[2], kind, path, size, mtime))
            if kind is None:
                unlabelled.append(path)
            else:
                kinds_seen[kind] += 1

    with_folder = len(folder_of)
    summary = f"artifacts: {with_folder}/{len(runs)} run(s) have a folder; {len(built.artifacts)} file(s)"
    if kinds_seen or unlabelled:
        parts = [f"{k} ({n})" for k, n in sorted(kinds_seen.items())]
        if unlabelled:
            names = list(dict.fromkeys(os.path.basename(u) for u in unlabelled))
            parts.append(f"unlabelled ({len(unlabelled)}, e.g. " + ", ".join(names[:3]) + ")")
        summary += ": " + ", ".join(parts)
    built.messages.append(summary)
    if shared:
        shown = ", ".join(shared[:3]) + (f", ... ({len(shared)} folders)" if len(shared) > 3 else "")
        built.warnings.append(f"artifacts: folder(s) shared by several runs are not run folders, skipped: {shown}")
    missing = Counter(k[1] for k in runs if k not in folder_of)
    if missing:
        built.warnings.append(
            "artifacts: runs without a folder: " + ", ".join(f"{e} ({n})" for e, n in missing.most_common(5))
            + (f", ... ({len(missing)} experiments)" if len(missing) > 5 else "")
        )


def build_root(root: Path, output: Optional[Path] = None, write: bool = True) -> Built:
    """Builds <root>/results.db (or output) from <root>/*/results.db and <root>/database.yaml."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise BuildError(f"root '{root}' is not a folder")
    defs_path = root / DEFINITIONS_FILE
    if defs_path.is_file():
        defs, files = load_definitions(defs_path)
    else:
        defs, files = Definitions(), []

    db_paths = sorted(p for p in root.glob(f"*/{DB_NAME}") if p.is_file())
    if not db_paths:
        raise BuildError(f"no experiment databases in '{root}' (looked for */{DB_NAME})")

    built = Built(
        kind="root", columns=[], rows=[], roles={}, alias_kinds=list(defs.aliases), aliases=alias_rows(defs),
        sources=[], definitions=file_digests(files), roots=[str(root)],
    )
    data_columns: List[str] = []
    seen_lower: Dict[str, str] = {}
    column_experiments: Dict[str, Set[str]] = defaultdict(set)
    db_mtimes: Dict[str, float] = {}
    clashing = set(RESERVED_NAMES) | set(defs.aliases)

    for db_path in db_paths:
        experiment = db_path.parent.name
        columns, rows = _read_experiment(db_path, experiment, defs)
        if not columns:
            built.warnings.append(f"'{db_path}' has no runs table; skipped")
            continue
        for name in columns:
            if name in clashing:
                raise BuildError(
                    f"experiment '{experiment}' has a column '{name}', which the database uses for "
                    "something else; rename it with 'rename:'"
                )
            other = seen_lower.setdefault(name.lower(), name)
            if other != name:
                raise BuildError(f"columns '{other}' and '{name}' differ only in case, which SQLite can't tell apart")
            if name not in column_experiments:
                data_columns.append(name)
            column_experiments[name].add(experiment)
        for row in rows:
            row["root"], row["experiment"] = str(root), experiment
        built.rows.extend(rows)
        mtime = db_path.stat().st_mtime
        db_mtimes[experiment] = mtime
        built.sources.append((str(root), experiment, str(db_path), len(rows), _utc(mtime)))

    built.roles = _assign_roles(defs, data_columns, column_experiments, root)
    _apply_aliases(built.rows, defs, built)
    _apply_since(built.rows, defs, built)
    _apply_run_time(built.rows, db_mtimes)
    _apply_artifacts(built.rows, defs, built)

    key_columns = sorted(n for n, info in built.roles.items() if info.role == "key")
    for row in built.rows:
        row["point_key"] = point_key(row, key_columns)

    built.columns = ["root", "experiment"] + list(defs.aliases) + [
        "point_key", "superseded", "run_time", "run_time_source", "run_dir"] + data_columns
    built.messages.insert(0, f"{root}: {len(built.sources)} experiment(s), {len(built.rows)} row(s)")

    if write:
        built.output = Path(output) if output else root / DB_NAME
        write_database(built, built.output)
    return built


# =========================================================================
# Global database
# =========================================================================

def build_global(config: Path, output: Optional[Path] = None, write_roots: bool = True) -> Built:
    """Rebuilds every root a global yaml lists, then combines them into its output."""
    roots, default_output = load_global(config)
    if len(set(roots)) != len(roots):
        raise DefinitionError(f"'{config}' lists a root more than once")
    parts = [build_root(r, write=write_roots) for r in roots]

    combined = Built(
        kind="global", columns=[], rows=[], roles={}, alias_kinds=[], aliases=[], sources=[],
        definitions=file_digests([Path(config).resolve()]), roots=[str(r) for r in roots],
    )
    aliases: Dict[Tuple[str, str], Tuple] = {}
    for part in parts:
        combined.messages.extend(part.messages)
        combined.warnings.extend(part.warnings)
        for name in part.columns:
            if name not in combined.columns:
                combined.columns.append(name)
        for name, info in part.roles.items():
            mine = combined.roles.get(name)
            if mine is None:
                combined.roles[name] = info
            elif not mine.same_meaning(info):
                raise BuildError(
                    f"column '{name}' is {mine.role} in one root and {info.role} in '{part.roots[0]}' "
                    "(or differs in better/rtol); the roots must agree"
                )
        for kind in part.alias_kinds:
            if kind not in combined.alias_kinds:
                combined.alias_kinds.append(kind)
        for row in part.aliases:
            existing = aliases.setdefault(row[:2], row)
            if existing != row:
                raise BuildError(f"alias '{row[1]}' ({row[0]}) is defined differently in two roots")
        combined.rows.extend(part.rows)
        combined.artifacts.extend(part.artifacts)
        combined.sources.extend(part.sources)
        combined.definitions.extend(d for d in part.definitions if d not in combined.definitions)
    combined.aliases = list(aliases.values())

    # Alias kind columns first, as in a root database
    fixed = ["root", "experiment"] + combined.alias_kinds + [
        "point_key", "superseded", "run_time", "run_time_source", "run_dir"]
    combined.columns = fixed + [c for c in combined.columns if c not in fixed]
    combined.messages.append(f"global: {len(parts)} root(s), {len(combined.rows)} row(s)")
    combined.output = Path(output) if output else default_output
    write_database(combined, combined.output)
    return combined


# =========================================================================
# Writing
# =========================================================================

def write_database(built: Built, path: Path) -> None:
    """Writes the database to path through a temporary file, so readers never see half of it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    try:
        # Columns without a type keep every value exactly as it came
        conn.execute(f"CREATE TABLE runs ({', '.join(map(_quote, built.columns))})")
        placeholders = ", ".join("?" for _ in built.columns)
        conn.executemany(
            f"INSERT INTO runs VALUES ({placeholders})",
            ([row.get(c) for c in built.columns] for row in built.rows),
        )
        conn.execute("CREATE INDEX runs_point_key ON runs (point_key)")
        for i, kind in enumerate(built.alias_kinds):
            conn.execute(f"CREATE INDEX runs_alias_{i} ON runs ({_quote(kind)})")

        conn.execute(
            "CREATE TABLE columns (name TEXT PRIMARY KEY, role TEXT NOT NULL, better TEXT, rtol REAL, "
            "source TEXT, position INTEGER)"
        )
        conn.executemany(
            "INSERT INTO columns VALUES (?, ?, ?, ?, ?, ?)",
            [(name, i.role, i.better, i.rtol, i.source, i.position)
             for name, i in built.roles.items() if name in built.columns],
        )
        conn.execute(
            "CREATE TABLE aliases (kind TEXT, name TEXT, fields TEXT, rules TEXT, since_commit TEXT, "
            "since_repo TEXT, PRIMARY KEY (kind, name))"
        )
        conn.executemany("INSERT INTO aliases VALUES (?, ?, ?, ?, ?, ?)", built.aliases)
        conn.execute(
            "CREATE TABLE artifacts (root TEXT, experiment TEXT, job_id TEXT, kind TEXT, path TEXT, size INTEGER, "
            "mtime TEXT)"
        )
        conn.executemany("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)", built.artifacts)
        conn.execute("CREATE INDEX artifacts_run ON artifacts (root, experiment, job_id)")
        conn.execute("CREATE TABLE sources (root TEXT, experiment TEXT, path TEXT, rows INTEGER, mtime TEXT)")
        conn.executemany("INSERT INTO sources VALUES (?, ?, ?, ?, ?)", built.sources)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany("INSERT INTO meta VALUES (?, ?)", [
            ("format", str(FORMAT_VERSION)),
            ("kind", built.kind),
            ("built_at", _utc(datetime.now(timezone.utc).timestamp())),
            ("slurmdunk_version", __version__),
            ("alias_kinds", json.dumps(built.alias_kinds)),
            ("roots", json.dumps(built.roots)),
            ("definitions", json.dumps(built.definitions)),
            ("default_rtol", repr(DEFAULT_RTOL)),
        ])
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp, path)


def build(target: Path, output: Optional[Path] = None) -> Built:
    """'slurmdunk db build': a folder is a root, a yaml file a global database."""
    target = Path(target)
    if target.is_dir():
        return build_root(target, output)
    if target.is_file():
        return build_global(target, output)
    raise BuildError(f"'{target}' is neither a root folder nor a global yaml file")
