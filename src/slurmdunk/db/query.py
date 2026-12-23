"""Reading a results database (root or global) from Python.

    import slurmdunk.db as sddb
    db = sddb.open("/scratch/.../results.db")
    db.codes()                       # code x commit: runs, superseded, experiments
    db.values("dipole")              # distinct values with counts
    res = db.select(code="diptrip-sdaw-T-py", dipole="dipole-kcbk-nlo-pdgm-median",
                    Q=2.0, x=0.01, beta=[0.2, 0.3, 0.4], neval=1e8)
    res.rows, res.warnings, res.missing, res.to_pandas()
    db.artifacts(res, kind="vegas_grid")   # the files those runs created

The rules of select are documented in docs/database.md and shared with the Julia
reader (julia/SlurmDunkDB); tests/db_conformance holds the cases both must pass.
Only the standard library is used; pandas is imported by to_pandas alone.
"""
import itertools
import json
import numbers
import sqlite3
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union

SUPPORTED_FORMAT = "1"
ARTIFACT_COLUMNS = ("root", "experiment", "job_id", "kind", "path", "size", "mtime")
_BATCH = 300  # runs per artifacts query, three parameters each


class QueryWarning(UserWarning):
    """Emitted by select for fallbacks, missing points and ambiguous requests."""


class QueryNote(NamedTuple):
    kind: str                  # 'fallback', 'missing' or 'varying'
    point: Dict[str, Any]      # the requested values of the point it is about
    message: str


@dataclass
class Column:
    name: str
    role: str
    better: Optional[str]
    rtol: Optional[float]
    position: int


@dataclass
class Result:
    columns: List[str]
    rows: List[Dict[str, Any]]
    warnings: List[QueryNote] = field(default_factory=list)
    missing: List[Dict[str, Any]] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)

    def to_pandas(self):
        import pandas as pd
        return pd.DataFrame(self.rows, columns=self.columns)


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _is_number(value: Any) -> bool:
    return isinstance(value, numbers.Real) and not isinstance(value, str)


def _close(a: Any, b: Any, rtol: float) -> bool:
    """Equal within rtol (relative to the larger); text compares exactly."""
    if a is None or b is None:
        return a is None and b is None
    if _is_number(a) and _is_number(b):
        return abs(a - b) <= rtol * max(abs(a), abs(b))
    return a == b


def _fmt(value: Any) -> str:
    return f"{value:.10g}" if isinstance(value, float) else str(value)


def _describe(point: Dict[str, Any]) -> str:
    return ", ".join(f"{k}={_fmt(v)}" for k, v in point.items()) or "(all rows)"


class Database:
    def __init__(self, path: Union[str, Path]):
        self.path = Path(path)
        if not self.path.is_file():
            raise FileNotFoundError(f"no database at '{self.path}'")
        self._conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
        meta = dict(self._conn.execute("SELECT key, value FROM meta"))
        if meta.get("format") != SUPPORTED_FORMAT:
            raise ValueError(
                f"'{self.path}' has format {meta.get('format')}; this SlurmDunk reads format {SUPPORTED_FORMAT}"
            )
        self.meta = meta
        self.alias_kinds: List[str] = json.loads(meta["alias_kinds"])
        self.run_columns = [r[1] for r in self._conn.execute("PRAGMA table_info(runs)")]
        self.column_info: Dict[str, Column] = {
            name: Column(name, role, better, rtol, position or 0)
            for name, role, better, rtol, position in self._conn.execute(
                "SELECT name, role, better, rtol, position FROM columns")
        }
        self.quality = sorted(
            (c for c in self.column_info.values() if c.role == "quality"), key=lambda c: (c.position, c.name)
        )
        self.has_artifacts = bool(self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifacts'").fetchone())

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _query(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        cur = self._conn.execute(sql, params)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def columns(self, role: Optional[str] = None) -> List[Dict[str, Any]]:
        """The columns with their roles, optionally only those of one role."""
        rows = self._query("SELECT name, role, better, rtol, source FROM columns ORDER BY role, name")
        return [r for r in rows if role is None or r["role"] == role]

    def codes(self) -> List[Dict[str, Any]]:
        """One row per code and git commit: number of runs, superseded runs, time span, experiments."""
        if "code" not in self.run_columns:
            raise ValueError(f"'{self.path}' has no 'code' column (no alias kind named 'code')")
        commit = "git_commit" if "git_commit" in self.run_columns else "NULL"
        return self._query(
            f"SELECT code, {commit} AS git_commit, COUNT(*) AS runs, SUM(superseded) AS superseded, "
            "MIN(run_time) AS first_run, MAX(run_time) AS last_run, "
            "GROUP_CONCAT(DISTINCT experiment) AS experiments "
            f"FROM runs GROUP BY code, {commit} ORDER BY code, first_run, git_commit"
        )

    def artifacts(self, rows: Union[Result, Sequence[Dict[str, Any]]],
                  kind: Optional[Union[str, Sequence[str]]] = None) -> List[Dict[str, Any]]:
        """The files the runs of these rows created, in the order of the rows, then by path.

        rows is a select Result or row dicts (they need root, experiment and job_id);
        kind limits the files to one or more kinds. Rows of the same run give its files once.
        """
        if not self.has_artifacts:
            return []
        row_list = rows.rows if isinstance(rows, Result) else list(rows)
        runs = list(dict.fromkeys(
            (r["root"], r["experiment"], str(r["job_id"])) for r in row_list if r.get("job_id") is not None))
        kinds = None if kind is None else ([kind] if isinstance(kind, str) else list(kind))
        found: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for start in range(0, len(runs), _BATCH):
            batch = runs[start:start + _BATCH]
            sql = (f"SELECT {', '.join(ARTIFACT_COLUMNS)} FROM artifacts WHERE (root, experiment, job_id) IN "
                   f"(VALUES {', '.join('(?, ?, ?)' for _ in batch)})")
            params: List[Any] = [v for run in batch for v in run]
            if kinds is not None:
                sql += f" AND kind IN ({', '.join('?' for _ in kinds)})"
                params += kinds
            for a in self._query(sql, params):
                found.setdefault((a["root"], a["experiment"], a["job_id"]), []).append(a)
        return [a for run in runs for a in sorted(found.get(run, []), key=lambda a: a["path"])]

    def values(self, column: str) -> List[Dict[str, Any]]:
        """The distinct values of a column, with the number of rows holding each."""
        if column not in self.run_columns:
            raise KeyError(f"no column '{column}' in '{self.path}'")
        q = _quote(column)
        return self._query(f"SELECT {q} AS value, COUNT(*) AS runs FROM runs GROUP BY {q} ORDER BY {q}")

    def select(self, request: Optional[Dict[str, Any]] = None, /, *, include_superseded: bool = False,
               **kwargs: Any) -> Result:
        """One row per requested point: the best run of it, as described in docs/database.md.

        Key columns take a value or a list (the requested points are all combinations);
        quality columns take one value, the minimum acceptable. Names that aren't valid
        keyword arguments go in the request dict.
        """
        req = dict(request or {})
        req.update(kwargs)
        keys, wanted = self._parse_request(req)
        rows = self._candidates(keys, wanted, include_superseded)
        return self._choose(rows, keys, wanted)

    # -----------------------------------------------------------------
    def _parse_request(self, req: Dict[str, Any]) -> Tuple[Dict[str, List[Any]], Dict[str, float]]:
        keys: Dict[str, List[Any]] = {}
        wanted: Dict[str, float] = {}
        for name, value in req.items():
            info = self.column_info.get(name)
            if info is None or name not in self.run_columns:
                raise KeyError(f"no column '{name}' in '{self.path}'")
            if info.role == "key":
                values = list(value) if isinstance(value, (list, tuple, set, range)) else [value]
                if not values:
                    raise ValueError(f"'{name}' is given an empty list")
                keys[name] = values
            elif info.role == "quality":
                if not _is_number(value):
                    raise ValueError(f"'{name}' is a quality column: give one number, the minimum acceptable")
                wanted[name] = value
            else:
                raise ValueError(f"'{name}' is an {info.role} column; select filters on key and quality columns")
        return keys, wanted

    def _candidates(self, keys: Dict[str, List[Any]], wanted: Dict[str, float],
                    include_superseded: bool) -> List[Dict[str, Any]]:
        """Rows that can match: a loose filter in SQL, made exact in _choose."""
        where: List[str] = []
        params: List[Any] = []
        for name, values in keys.items():
            q, rtol = _quote(name), self.column_info[name].rtol or 0.0
            parts = []
            texts = [v for v in values if isinstance(v, str)]
            if texts:
                parts.append(f"{q} IN ({', '.join('?' for _ in texts)})")
                params += texts
            for v in values:
                if _is_number(v):
                    parts.append(f"(typeof({q}) IN ('integer', 'real') AND abs({q} - ?) <= ? * max(abs({q}), abs(?)))")
                    params += [v, rtol, v]
            where.append("(" + " OR ".join(parts) + ")")
        for name, v in wanted.items():
            info = self.column_info[name]
            q, slack = _quote(name), (info.rtol or 0.0) * abs(v)
            op, bound = (">=", v - slack) if info.better == "higher" else ("<=", v + slack)
            where.append(f"(typeof({q}) IN ('integer', 'real') AND {q} {op} ?)")
            params.append(bound)
        if "status" in self.run_columns:
            where.append("(status IS NULL OR status = 'completed')")
        if not include_superseded:
            where.append("superseded = 0")
        sql = "SELECT * FROM runs" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY rowid"
        return self._query(sql, params)

    def _choose(self, rows: List[Dict[str, Any]], keys: Dict[str, List[Any]], wanted: Dict[str, float]) -> Result:
        names = list(keys)
        rtols = {n: self.column_info[n].rtol or 0.0 for n in names}

        def requested_index(name: str, value: Any) -> Optional[int]:
            for i, v in enumerate(keys[name]):
                if _close(value, v, rtols[name]):
                    return i
            return None

        # requested point -> point_key -> rows, in table order
        groups: Dict[Tuple[int, ...], Dict[str, List[Dict[str, Any]]]] = {}
        for row in rows:
            combo = tuple(requested_index(n, row.get(n)) for n in names)
            if None not in combo:
                groups.setdefault(combo, {}).setdefault(row["point_key"], []).append(row)

        result = Result(columns=self.run_columns + ["fallback", "n_equivalent"], rows=[])
        key_columns = [c.name for c in self.column_info.values() if c.role == "key" and c.name in self.run_columns]
        for combo in itertools.product(*(range(len(keys[n])) for n in names)):
            point = {n: keys[n][i] for n, i in zip(names, combo)}
            points = groups.get(combo)
            if not points:
                result.missing.append(point)
                floor = "".join(f", {n} {'≥' if self.column_info[n].better == 'higher' else '≤'} {_fmt(v)}"
                                for n, v in wanted.items())
                result.warnings.append(QueryNote("missing", point, f"no result for {_describe(point)}{floor}"))
                continue
            chosen = [self._best(group, wanted, point, result) for group in points.values()]
            if len(chosen) > 1:
                differ = [c for c in key_columns if c not in keys
                          and len({json.dumps(r.get(c)) for r in chosen}) > 1]
                result.warnings.append(QueryNote(
                    "varying", point,
                    f"{_describe(point)}: {len(chosen)} points, differing in {', '.join(differ)}; one row each",
                ))
            result.rows.extend(chosen)

        for kind in ("fallback", "missing", "varying"):
            lines = [n.message for n in result.warnings if n.kind == kind]
            if lines:
                shown = "\n  ".join(lines[:20]) + (f"\n  ... ({len(lines)} in all)" if len(lines) > 20 else "")
                warnings.warn(f"{kind}:\n  {shown}", QueryWarning, stacklevel=3)
        return result

    def _best(self, group: List[Dict[str, Any]], wanted: Dict[str, float], point: Dict[str, Any],
              result: Result) -> Dict[str, Any]:
        """The run to report for one point: best quality level, then the most recent run."""
        quality = [c for c in self.quality if c.name in self.run_columns]
        fallback = False
        pool = group
        if wanted:
            exact = [r for r in group
                     if all(_close(r.get(n), v, self.column_info[n].rtol or 0.0) for n, v in wanted.items())]
            if exact:
                pool = exact
            else:
                fallback = True

        def strength(row: Dict[str, Any]) -> Tuple:
            out = []
            for c in quality:
                v = row.get(c.name)
                if not _is_number(v):
                    out.append((0, 0.0))
                else:
                    out.append((1, v if c.better == "higher" else -v))
            return tuple(out)

        best = max(pool, key=strength)  # the first of equals, in table order
        level = [r for r in pool if all(_close(r.get(c.name), best.get(c.name), c.rtol or 0.0) for c in quality)]
        latest = max(level, key=lambda r: r.get("run_time") or "")
        row = dict(latest, fallback=fallback, n_equivalent=len(level))
        if fallback:
            asked = ", ".join(f"{n}={_fmt(v)}" for n, v in wanted.items())
            got = ", ".join(f"{n}={_fmt(latest.get(n))}" for n in wanted)
            result.warnings.append(QueryNote(
                "fallback", point, f"{_describe(point)}: no run with {asked}; using {got}"))
        return row


def open(path: Union[str, Path]) -> Database:  # noqa: A001 - mirrors sqlite3.connect / open
    """Opens a root or global database read-only."""
    return Database(path)
