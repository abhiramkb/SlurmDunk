"""
    SlurmDunkDB

Reads SlurmDunk results databases (root or global, built by `slurmdunk db build`) from
Julia. The selection rules are those of the Python reader (`slurmdunk.db`), documented
in SlurmDunk's docs/database.md; both pass the cases in tests/db_conformance.

    using SlurmDunkDB, DataFrames
    db = Database("/scratch/.../results.db")
    codes(db)                       # code x commit: runs, superseded, experiments
    values(db, "dipole")            # distinct values with counts
    df = select(db; code="diptrip-sdaw-T-py", dipole="dipole-kcbk-nlo-pdgm-median",
                Q=2.0, x=0.01, beta=[0.2, 0.3, 0.4], neval=1e8)
    metadata(df, "missing"), metadata(df, "warnings")
    artifacts(db, df; kind="vegas_grid")   # the files those runs created
"""
module SlurmDunkDB

using DataFrames
using DBInterface
using Printf
using SQLite

import Base: close, values
import DataFrames: select

export Database, QueryNote, artifacts, codes, columns_of, select, values

const SUPPORTED_FORMAT = "1"

struct Column
    name::String
    role::String
    better::Union{Nothing,String}
    rtol::Union{Nothing,Float64}
    position::Int
end

"""A warning about one requested point: `kind` is "fallback", "missing" or "varying"."""
struct QueryNote
    kind::String
    point::Dict{String,Any}
    message::String
end

struct Database
    path::String
    conn::SQLite.DB
    meta::Dict{String,String}
    run_columns::Vector{String}
    column_order::Vector{String}
    column_info::Dict{String,Column}
    quality::Vector{Column}
end

nothing_if_missing(x) = ismissing(x) ? nothing : x

"""
    Database(path)

Opens a root or global database built by `slurmdunk db build`.
"""
function Database(path::AbstractString)
    isfile(path) || throw(ArgumentError("no database at '$path'"))
    conn = SQLite.DB(path)
    meta = Dict{String,String}()
    for r in DBInterface.execute(conn, "SELECT key, value FROM meta")
        meta[String(r.key)] = String(r.value)
    end
    format = get(meta, "format", "?")
    format == SUPPORTED_FORMAT ||
        error("'$path' has format $format; this reader reads format $SUPPORTED_FORMAT")
    run_columns = [String(r.name) for r in DBInterface.execute(conn, "PRAGMA table_info(runs)")]
    order = String[]
    info = Dict{String,Column}()
    for r in DBInterface.execute(conn, "SELECT name, role, better, rtol, position FROM columns ORDER BY rowid")
        name = String(r.name)
        push!(order, name)
        info[name] = Column(name, String(r.role), nothing_if_missing(r.better),
                            ismissing(r.rtol) ? nothing : Float64(r.rtol),
                            ismissing(r.position) ? 0 : Int(r.position))
    end
    quality = sort([c for c in values(info) if c.role == "quality"]; by=c -> (c.position, c.name))
    return Database(String(path), conn, meta, run_columns, order, info, quality)
end

close(db::Database) = DBInterface.close!(db.conn)

quote_name(name::AbstractString) = "\"" * replace(name, "\"" => "\"\"") * "\""

query(db::Database, sql::AbstractString, params=()) = DataFrame(DBInterface.execute(db.conn, sql, collect(Any, params)))

"""
    columns_of(db[, role])

The columns of the database with their roles, optionally only those of one role.
"""
function columns_of(db::Database, role::Union{Nothing,AbstractString}=nothing)
    df = query(db, "SELECT name, role, better, rtol, source FROM columns ORDER BY role, name")
    return role === nothing ? df : df[df.role .== role, :]
end

"""
    codes(db)

One row per code and git commit: runs, superseded runs, time span and experiments.
"""
function codes(db::Database)
    "code" in db.run_columns || error("'$(db.path)' has no 'code' column (no alias kind named 'code')")
    commit = "git_commit" in db.run_columns ? "git_commit" : "NULL"
    return query(db, "SELECT code, $commit AS git_commit, COUNT(*) AS runs, SUM(superseded) AS superseded, " *
                     "MIN(run_time) AS first_run, MAX(run_time) AS last_run, " *
                     "GROUP_CONCAT(DISTINCT experiment) AS experiments " *
                     "FROM runs GROUP BY code, $commit ORDER BY code, first_run, git_commit")
end

"""
    values(db, column)

The distinct values of a column, with the number of rows holding each.
"""
function values(db::Database, column::AbstractString)
    column in db.run_columns || throw(ArgumentError("no column '$column' in '$(db.path)'"))
    q = quote_name(column)
    return query(db, "SELECT $q AS value, COUNT(*) AS runs FROM runs GROUP BY $q ORDER BY $q")
end
values(db::Database, column::Symbol) = values(db, String(column))

const ARTIFACT_COLUMNS = ["root", "experiment", "job_id", "kind", "path", "size", "mtime"]
const BATCH = 300  # runs per artifacts query, three parameters each

"""
    artifacts(db, rows; kind=nothing)

The files the runs of `rows` (a DataFrame from `select`, or any table with root,
experiment and job_id) created, in the order of the rows, then by path. `kind` limits
them to one kind or a vector of kinds. Rows of the same run give its files once.
"""
function artifacts(db::Database, rows; kind=nothing)
    out = DataFrame([c => Any[] for c in ARTIFACT_COLUMNS])
    has_table = !isempty(query(db, "SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name='artifacts'"))
    has_table || return out
    runs = Tuple{String,String,String}[]
    for r in eachrow(DataFrame(rows))
        ismissing(r.job_id) && continue
        run = (String(r.root), String(r.experiment), string(r.job_id))
        run in runs || push!(runs, run)
    end
    kinds = kind === nothing ? nothing : (kind isa AbstractString ? [String(kind)] : String.(collect(kind)))
    found = Dict{Tuple{String,String,String},Vector{Any}}()
    for batch in Iterators.partition(runs, BATCH)
        sql = "SELECT $(join(ARTIFACT_COLUMNS, ", ")) FROM artifacts WHERE (root, experiment, job_id) IN " *
              "(VALUES $(join(fill("(?, ?, ?)", length(batch)), ", ")))"
        params = Any[v for run in batch for v in run]
        if kinds !== nothing
            sql *= " AND kind IN ($(join(fill("?", length(kinds)), ", ")))"
            append!(params, kinds)
        end
        for a in eachrow(query(db, sql, params))
            push!(get!(found, (String(a.root), String(a.experiment), String(a.job_id)), Any[]), a)
        end
    end
    for run in runs
        for a in sort(get(found, run, Any[]); by=a -> a.path)
            push!(out, Tuple(a[c] for c in ARTIFACT_COLUMNS))
        end
    end
    return out
end

# ---------------------------------------------------------------------------
# select
# ---------------------------------------------------------------------------

isnumber(x) = x isa Real

function isclose(a, b, rtol::Float64)
    (ismissing(a) || a === nothing || ismissing(b) || b === nothing) &&
        return (ismissing(a) || a === nothing) && (ismissing(b) || b === nothing)
    isnumber(a) && isnumber(b) && return abs(a - b) <= rtol * max(abs(a), abs(b))
    return isequal(a, b)
end

fmt(x::AbstractFloat) = @sprintf("%.10g", x)
fmt(x) = string(x)
describe(point::Vector{Pair{String,Any}}) = isempty(point) ? "(all rows)" : join(("$k=$(fmt(v))" for (k, v) in point), ", ")

rtol_of(db::Database, name) = something(db.column_info[name].rtol, 0.0)

# Combinations in the order of Python's itertools.product: the last name varies fastest
function combinations(lengths::Vector{Int})
    ranges = [1:n for n in reverse(lengths)]
    return [Tuple(reverse(collect(c))) for c in vec(collect(Iterators.product(ranges...)))]
end

"""
    select(db; include_superseded=false, column=value, ...)
    select(db, request; include_superseded=false)

One row per requested point: its best run. Key columns take a value or a vector (the
requested points are all combinations, the last name varying fastest); quality columns
take one number, the minimum acceptable. `request` is a vector of `name => value` pairs
(for names that aren't valid keywords).

The result carries `metadata(df, "missing")` (requested points with no run) and
`metadata(df, "warnings")` (`QueryNote`s); warnings are also logged with `@warn`.
"""
select(db::Database; include_superseded::Bool=false, kwargs...) =
    select(db, Pair{String,Any}[String(k) => v for (k, v) in pairs(kwargs)]; include_superseded)

select(db::Database, request::AbstractDict; include_superseded::Bool=false) =
    select(db, Pair{String,Any}[String(k) => v for (k, v) in pairs(request)]; include_superseded)

function select(db::Database, request::AbstractVector{<:Pair}; include_superseded::Bool=false)
    keys = Pair{String,Vector{Any}}[]
    wanted = Pair{String,Any}[]
    for (name, value) in request
        name = String(name)
        info = get(db.column_info, name, nothing)
        (info === nothing || !(name in db.run_columns)) && throw(ArgumentError("no column '$name' in '$(db.path)'"))
        if info.role == "key"
            vals = value isa Union{AbstractVector,Tuple,AbstractRange,AbstractSet} ? collect(Any, value) : Any[value]
            isempty(vals) && throw(ArgumentError("'$name' is given an empty list"))
            push!(keys, name => vals)
        elseif info.role == "quality"
            isnumber(value) || throw(ArgumentError("'$name' is a quality column: give one number, the minimum acceptable"))
            push!(wanted, name => value)
        else
            throw(ArgumentError("'$name' is an $(info.role) column; select filters on key and quality columns"))
        end
    end
    rows = candidates(db, keys, wanted, include_superseded)
    return choose(db, rows, keys, wanted)
end

function candidates(db::Database, keys, wanted, include_superseded::Bool)
    clauses = String[]
    params = Any[]
    for (name, vals) in keys
        q, rtol = quote_name(name), rtol_of(db, name)
        parts = String[]
        texts = [v for v in vals if v isa AbstractString]
        if !isempty(texts)
            push!(parts, "$q IN ($(join(fill("?", length(texts)), ", ")))")
            append!(params, texts)
        end
        for v in vals
            if isnumber(v)
                push!(parts, "(typeof($q) IN ('integer', 'real') AND abs($q - ?) <= ? * max(abs($q), abs(?)))")
                append!(params, [v, rtol, v])
            end
        end
        push!(clauses, "(" * join(parts, " OR ") * ")")
    end
    for (name, v) in wanted
        info = db.column_info[name]
        slack = something(info.rtol, 0.0) * abs(v)
        op, bound = info.better == "higher" ? (">=", v - slack) : ("<=", v + slack)
        push!(clauses, "(typeof($(quote_name(name))) IN ('integer', 'real') AND $(quote_name(name)) $op ?)")
        push!(params, bound)
    end
    "status" in db.run_columns && push!(clauses, "(status IS NULL OR status = 'completed')")
    include_superseded || push!(clauses, "superseded = 0")
    sql = "SELECT * FROM runs" * (isempty(clauses) ? "" : " WHERE " * join(clauses, " AND ")) * " ORDER BY rowid"
    df = query(db, sql, params)
    if nrow(df) == 0  # an empty result has no column names; take them from the table
        df = DataFrame([name => Any[] for name in db.run_columns])
    end
    return df
end

function choose(db::Database, rows::DataFrame, keys, wanted)
    names = first.(keys)
    keymap = Dict(keys)
    function requested_index(name, value)
        for (i, v) in enumerate(keymap[name])
            isclose(value, v, rtol_of(db, name)) && return i
        end
        return nothing
    end

    # requested point -> point_key -> row indices, in table order
    groups = Dict{Tuple,Tuple{Vector{String},Dict{String,Vector{Int}}}}()
    for i in 1:nrow(rows)
        combo = Tuple(requested_index(n, rows[i, n]) for n in names)
        any(isnothing, combo) && continue
        order, members = get!(() -> (String[], Dict{String,Vector{Int}}()), groups, combo)
        pk = String(rows[i, "point_key"])
        haskey(members, pk) || push!(order, pk)
        push!(get!(members, pk, Int[]), i)
    end

    notes = QueryNote[]
    missing_points = Dict{String,Any}[]
    chosen = Int[]
    fallbacks = Bool[]
    n_equivalent = Int[]
    key_columns = [c for c in db.column_order if db.column_info[c].role == "key" && c in db.run_columns]
    for combo in combinations([length(v) for (_, v) in keys])
        point = Pair{String,Any}[n => keymap[n][i] for (n, i) in zip(names, combo)]
        entry = get(groups, combo, nothing)
        if entry === nothing
            push!(missing_points, Dict{String,Any}(point))
            floor = join((", $n $(db.column_info[n].better == "higher" ? "≥" : "≤") $(fmt(v))" for (n, v) in wanted), "")
            push!(notes, QueryNote("missing", Dict{String,Any}(point), "no result for $(describe(point))$floor"))
            continue
        end
        order, members = entry
        picked = [best(db, rows, members[pk], wanted, point, notes) for pk in order]
        if length(picked) > 1
            differ = [c for c in key_columns if !haskey(keymap, c) &&
                      length(unique(rows[i, c] for (i, _, _) in picked)) > 1]
            push!(notes, QueryNote("varying", Dict{String,Any}(point),
                "$(describe(point)): $(length(picked)) points, differing in $(join(differ, ", ")); one row each"))
        end
        for (i, fb, n) in picked
            push!(chosen, i); push!(fallbacks, fb); push!(n_equivalent, n)
        end
    end

    out = rows[chosen, :]
    out.fallback = fallbacks
    out.n_equivalent = n_equivalent
    for kind in ("fallback", "missing", "varying")
        lines = [n.message for n in notes if n.kind == kind]
        isempty(lines) && continue
        shown = join(first(lines, 20), "\n  ") * (length(lines) > 20 ? "\n  ... ($(length(lines)) in all)" : "")
        @warn "$kind:\n  $shown"
    end
    metadata!(out, "missing", missing_points)
    metadata!(out, "warnings", notes)
    return out
end

# The run to report for one point: best quality level, then the most recent run.
# Returns (row index, fallback, number of equivalent runs).
function best(db::Database, rows::DataFrame, group::Vector{Int}, wanted, point, notes)
    quality = [c for c in db.quality if c.name in db.run_columns]
    fallback = false
    pool = group
    if !isempty(wanted)
        exact = [i for i in group if all(isclose(rows[i, n], v, rtol_of(db, n)) for (n, v) in wanted)]
        if isempty(exact)
            fallback = true
        else
            pool = exact
        end
    end
    strength(i) = Tuple(begin
        v = rows[i, c.name]
        isnumber(v) ? (1, c.better == "higher" ? Float64(v) : -Float64(v)) : (0, 0.0)
    end for c in quality)
    top = argmax(strength, pool)  # the element itself; the first of equals, in table order
    level = [i for i in pool if all(isclose(rows[i, c.name], rows[top, c.name], something(c.rtol, 0.0)) for c in quality)]
    run_time(i) = (t = rows[i, "run_time"]; ismissing(t) ? "" : String(t))
    latest = argmax(run_time, level)
    if fallback
        asked = join(("$n=$(fmt(v))" for (n, v) in wanted), ", ")
        got = join(("$n=$(fmt(rows[latest, n]))" for (n, _) in wanted), ", ")
        push!(notes, QueryNote("fallback", Dict{String,Any}(point), "$(describe(point)): no run with $asked; using $got"))
    end
    return (latest, fallback, length(level))
end

end # module
