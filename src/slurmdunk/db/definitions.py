"""Definitions of a results database: database.yaml in a root, and the global yaml.

A root's database.yaml says how to read the experiment databases below it: column
renames, the role of every column (key, quality, info, output), and aliases that give
names to codes, dipoles and other field values. Shared definitions live in a separate
file that roots pull in with 'include'. The global yaml only lists roots and the output.
"""
import fnmatch
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

ROLES = ("key", "quality", "info", "output")
DEFAULT_RTOL = 1e-9

# Columns the build adds to every row; definitions may not use these names
ADDED_COLUMNS = ("root", "experiment", "point_key", "superseded", "run_time", "run_time_source", "run_dir")
# Columns a query adds to its result rows
QUERY_COLUMNS = ("fallback", "n_equivalent")
RESERVED_NAMES = ADDED_COLUMNS + QUERY_COLUMNS

# Fields an alias rule can match on besides the data columns
RULE_FIELDS = ("root", "experiment")


class DefinitionError(ValueError):
    """A definitions file that can't be read or doesn't make sense; the message says why."""


class ColumnSpec(BaseModel):
    """The role of one column. 'key: Q' is shorthand for {role: key}."""
    model_config = {"extra": "forbid"}

    role: str
    better: Optional[str] = None
    rtol: Optional[float] = None

    @model_validator(mode="after")
    def check(self) -> "ColumnSpec":
        if self.role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}, not '{self.role}'")
        if self.role == "quality":
            if self.better not in ("higher", "lower"):
                raise ValueError("a quality column needs 'better: higher' or 'better: lower'")
        elif self.better is not None:
            raise ValueError("'better' is only for quality columns")
        if self.rtol is not None:
            if self.role not in ("key", "quality"):
                raise ValueError("'rtol' is only for key and quality columns")
            if self.rtol < 0:
                raise ValueError("'rtol' can't be negative")
        return self

    def effective_rtol(self) -> Optional[float]:
        if self.role not in ("key", "quality"):
            return None
        return DEFAULT_RTOL if self.rtol is None else self.rtol


class Rename(BaseModel):
    """Renames column 'from' to 'to' in the experiments whose names match 'experiments'."""
    model_config = {"extra": "forbid", "populate_by_name": True}

    old: str = Field(alias="from")
    new: str = Field(alias="to")
    experiments: List[str] = Field(default_factory=lambda: ["*"])

    @field_validator("experiments", mode="before")
    @classmethod
    def one_or_more(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value

    def applies_to(self, experiment: str) -> bool:
        return match_patterns(experiment, self.experiments)


class Since(BaseModel):
    """Runs of an aliased code whose commit doesn't descend from 'commit' are superseded.

    'repo' is the repository to look the commits up in; without it, each run's
    git_repo column is used.
    """
    model_config = {"extra": "forbid"}

    commit: str
    repo: Optional[Path] = None

    @field_validator("commit", mode="before")
    @classmethod
    def as_text(cls, value: Any) -> Any:
        # An all-digit hash reads as a number in YAML
        return str(value) if isinstance(value, (int, float)) else value


class Alias(BaseModel):
    """One alias: a row gets this name when any of the rules matches it.

    A rule maps fields to glob patterns; every field of the rule must match. For one
    field, a list of patterns matches when one of its plain globs does and none of its
    '!' globs does (see match_patterns). A row without the field never matches.
    """
    model_config = {"extra": "forbid"}

    match: List[Dict[str, List[str]]]
    since: Optional[Since] = None

    @field_validator("match", mode="before")
    @classmethod
    def normalize_rules(cls, value: Any) -> Any:
        rules = [value] if isinstance(value, dict) else value
        if not isinstance(rules, list) or not rules:
            raise ValueError("'match' needs a rule (field: pattern) or a list of rules")
        out = []
        for rule in rules:
            if not isinstance(rule, dict) or not rule:
                raise ValueError("each rule of 'match' must map fields to patterns")
            out.append({str(f): [str(p) for p in (v if isinstance(v, list) else [v])] for f, v in rule.items()})
        return out

    def matches(self, row: Dict[str, Any]) -> bool:
        for rule in self.match:
            if all(row.get(f) is not None and match_patterns(text_of(row[f]), pats) for f, pats in rule.items()):
                return True
        return False


class AliasKind(BaseModel):
    """A family of aliases, e.g. 'code' or 'dipole'. Its name becomes a column of the
    database holding the alias name, or, for rows no alias matches, the first non-empty
    value among 'field'."""
    model_config = {"extra": "forbid"}

    field: List[str]
    names: Dict[str, Alias] = Field(default_factory=dict)

    @field_validator("field", mode="before")
    @classmethod
    def one_or_more(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value


# Where a run's folder is looked for, in order, when the definitions don't say
DEFAULT_RUN_DIR = ["{json_dir}", "{save_dir}", "{exp_dir}/{job_id}"]


def is_special_glob(pattern: str) -> bool:
    """A kind glob resolved on its own (files outside the run folder), not matched
    against the names of the files in the run folder."""
    return "{" in pattern or pattern.startswith("/")


class Artifacts(BaseModel):
    """The files runs created. Every file in a run's folder is recorded; 'kinds' label
    them by file-name glob (the first declared kind that matches). 'run_dir' lists
    templates for the run's folder, the first existing one being used."""
    model_config = {"extra": "forbid"}

    run_dir: Optional[List[str]] = None
    kinds: Dict[str, List[str]] = Field(default_factory=dict)

    @field_validator("run_dir", mode="before")
    @classmethod
    def one_or_more(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value

    @field_validator("kinds", mode="before")
    @classmethod
    def globs(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: [v] if isinstance(v, str) else v for k, v in value.items()}
        return value

    def run_dir_templates(self) -> List[str]:
        return list(DEFAULT_RUN_DIR) if self.run_dir is None else list(self.run_dir)


class Definitions(BaseModel):
    model_config = {"extra": "forbid"}

    include: List[str] = Field(default_factory=list)
    rename: List[Rename] = Field(default_factory=list)
    columns: Dict[str, ColumnSpec] = Field(default_factory=dict)
    aliases: Dict[str, AliasKind] = Field(default_factory=dict)
    artifacts: Artifacts = Field(default_factory=Artifacts)

    @field_validator("rename", mode="before")
    @classmethod
    def rename_mapping(cls, value: Any) -> Any:
        """{old: new} is shorthand for a list of {from: old, to: new}."""
        if isinstance(value, dict):
            return [{"from": k, "to": v} for k, v in value.items()]
        return value

    @field_validator("columns", mode="before")
    @classmethod
    def role_shorthand(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: {"role": v} if isinstance(v, str) else v for k, v in value.items()}
        return value

    @field_validator("include", mode="before")
    @classmethod
    def include_list(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value


class GlobalDefinitions(BaseModel):
    """The global yaml: which roots to combine, and where the combined database goes."""
    model_config = {"extra": "forbid"}

    roots: List[str]
    output: str


# =========================================================================
# Helpers shared with the build
# =========================================================================

def text_of(value: Any) -> str:
    """The text a pattern is matched against: integral floats lose their '.0'."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def match_patterns(text: str, patterns: List[str]) -> bool:
    """True when the text matches one of the plain globs (or there are none) and none of
    the '!' globs: ['median_*', 'allbks_*', '!*_xla'] or ['!kcbk_*', '!largeQ_*']."""
    plain = [p for p in patterns if not p.startswith("!")]
    excluded = [p[1:] for p in patterns if p.startswith("!")]
    if plain and not any(fnmatch.fnmatchcase(text, p) for p in plain):
        return False
    return not any(fnmatch.fnmatchcase(text, p) for p in excluded)


def _load_yaml(path: Path) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except OSError as e:
        raise DefinitionError(f"can't read '{path}': {e.strerror}") from None
    except yaml.YAMLError as e:
        raise DefinitionError(f"'{path}' is not valid YAML: {e}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise DefinitionError(f"'{path}' must be a mapping of keys to values")
    return data


def _validation_message(path: Path, error: ValidationError) -> str:
    lines = [f"'{path}':"]
    for err in error.errors():
        where = ".".join(str(p) for p in err["loc"])
        lines.append(f"  {where}: {err['msg']}")
    return "\n".join(lines)


def _merge(into: Definitions, other: Definitions, into_name: str, other_name: str) -> None:
    """Adds other's definitions to into; the same name defined two ways is an error."""
    def conflict(what: str) -> DefinitionError:
        return DefinitionError(f"{what} is defined differently in '{into_name}' and '{other_name}'")

    for name, spec in other.columns.items():
        if name in into.columns and into.columns[name] != spec:
            raise conflict(f"column '{name}'")
        into.columns.setdefault(name, spec)

    for rename in other.rename:
        for existing in into.rename:
            if existing.old == rename.old and existing.experiments == rename.experiments and existing.new != rename.new:
                raise conflict(f"rename of '{rename.old}'")
        if rename not in into.rename:
            into.rename.append(rename)

    for kind, spec in other.aliases.items():
        if kind not in into.aliases:
            into.aliases[kind] = spec.model_copy(deep=True)
            continue
        mine = into.aliases[kind]
        if mine.field != spec.field:
            raise conflict(f"the field of alias kind '{kind}'")
        for name, alias in spec.names.items():
            if name in mine.names and mine.names[name] != alias:
                raise conflict(f"alias '{name}' ({kind})")
            mine.names.setdefault(name, alias)

    mine_a, other_a = into.artifacts, other.artifacts
    if other_a.run_dir is not None:
        if mine_a.run_dir is not None and mine_a.run_dir != other_a.run_dir:
            raise conflict("artifacts.run_dir")
        mine_a.run_dir = list(other_a.run_dir)
    for kind, patterns in other_a.kinds.items():
        if kind in mine_a.kinds and mine_a.kinds[kind] != patterns:
            raise conflict(f"artifact kind '{kind}'")
        mine_a.kinds.setdefault(kind, list(patterns))


def load_definitions(path: Path, _seen: Tuple[Path, ...] = ()) -> Tuple[Definitions, List[Path]]:
    """Reads a definitions file and everything it includes (paths relative to the file).

    Returns the merged definitions and every file read, in order, for the database's
    record of what it was built from.
    """
    path = Path(path).resolve()
    if path in _seen:
        chain = " -> ".join(str(p) for p in _seen + (path,))
        raise DefinitionError(f"include cycle: {chain}")
    try:
        defs = Definitions.model_validate(_load_yaml(path))
    except ValidationError as e:
        raise DefinitionError(_validation_message(path, e)) from None

    files = [path]
    for inc in defs.include:
        inc_path = Path(inc) if Path(inc).is_absolute() else path.parent / inc
        included, inc_files = load_definitions(inc_path, _seen + (path,))
        _merge(defs, included, str(path), str(inc_path))
        files.extend(f for f in inc_files if f not in files)
    defs.include = []
    check_definitions(defs, str(path))
    return defs, files


def check_definitions(defs: Definitions, where: str) -> None:
    """Checks that hold once all includes are merged."""
    for name in list(defs.columns) + list(defs.aliases):
        if name in RESERVED_NAMES:
            raise DefinitionError(f"'{where}': '{name}' is reserved for a column the database adds")
    for kind, spec in defs.aliases.items():
        if kind in defs.columns:
            raise DefinitionError(
                f"'{where}': alias kind '{kind}' is also listed under columns; its column is a key "
                "column by definition"
            )
        if not spec.field:
            raise DefinitionError(f"'{where}': alias kind '{kind}' needs at least one field")
        for field in spec.field:
            declared = defs.columns.get(field)
            if declared is not None and declared.role != "info":
                raise DefinitionError(
                    f"'{where}': '{field}' is the field of alias kind '{kind}', so its role is info "
                    f"(the '{kind}' column is the key); it can't be declared {declared.role}"
                )


def load_global(path: Path) -> Tuple[List[Path], Path]:
    """The roots (as absolute paths) and the output file of a global yaml."""
    path = Path(path).resolve()
    try:
        spec = GlobalDefinitions.model_validate(_load_yaml(path))
    except ValidationError as e:
        raise DefinitionError(_validation_message(path, e)) from None
    def absolute(p: str) -> Path:
        return Path(p) if Path(p).is_absolute() else (path.parent / p).resolve()
    roots = [absolute(r) for r in spec.roots]
    if not roots:
        raise DefinitionError(f"'{path}': 'roots' lists no root")
    return roots, absolute(spec.output)


def file_digests(files: List[Path]) -> List[Dict[str, str]]:
    return [{"path": str(f), "sha256": hashlib.sha256(f.read_bytes()).hexdigest()} for f in files]


def alias_rows(defs: Definitions) -> List[Tuple[str, str, str, str, Optional[str], Optional[str]]]:
    """The aliases table: (kind, name, fields, rules, since_commit, since_repo)."""
    out = []
    for kind, spec in defs.aliases.items():
        for name, alias in spec.names.items():
            since = alias.since
            out.append((
                kind, name, json.dumps(spec.field), json.dumps(alias.match),
                since.commit if since else None,
                str(since.repo) if since and since.repo else None,
            ))
    return out
