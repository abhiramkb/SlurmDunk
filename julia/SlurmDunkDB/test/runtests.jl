# The query cases shared with the Python reader (SlurmDunk/tests/db_conformance), run on
# the databases committed there. Regenerate those with tests/db_conformance/regenerate.py.
using DataFrames
using JSON3
using Logging
using SlurmDunkDB
using Test

const HERE = normpath(joinpath(@__DIR__, "..", "..", "..", "tests", "db_conformance"))

plain(x::JSON3.Array) = Any[plain(v) for v in x]
plain(x::JSON3.Object) = Dict{String,Any}(String(k) => plain(v) for (k, v) in pairs(x))
plain(x::AbstractString) = String(x)
plain(x) = x

const CASES = JSON3.read(read(joinpath(HERE, "cases.json"), String))
const DBS = Dict("root" => Database(joinpath(HERE, "root.db")), "global" => Database(joinpath(HERE, "global.db")))

@testset "conformance" begin
    for case in CASES
        @testset "$(case.name)" begin
            request = Pair{String,Any}[String(k) => plain(v) for (k, v) in pairs(case.request)]
            df = with_logger(NullLogger()) do
                select(DBS[String(case.db)], request; include_superseded=get(case, :include_superseded, false))
            end
            expect = case.expect
            @test collect(df.job_id) == plain(expect.job_ids)
            @test collect(df.fallback) == plain(expect.fallback)
            @test collect(df.n_equivalent) == plain(expect.n_equivalent)
            @test isequal(metadata(df, "missing"), plain(expect.missing))
            @test isequal([Any[n.kind, n.point] for n in metadata(df, "warnings")], plain(expect.notes))
            files = artifacts(DBS[String(case.db)], df)
            got = [Any[a.job_id, ismissing(a.kind) ? nothing : a.kind, basename(a.path)] for a in eachrow(files)]
            @test isequal(got, plain(expect.artifacts))
        end
    end
end

@testset "reader" begin
    db = DBS["root"]
    c = codes(db)
    @test c.code == ["prog-L-py", "prog-T-kcbk-py", "prog-T-py", "prog-T-py"]
    @test sort(c.runs) == [1, 1, 1, 12]
    v = values(db, "dipole")
    @test v.value == ["/dip/bks/0.dat", "dip-median"] && v.runs == [1, 14]
    @test columns_of(db, "quality").name == ["neval"]
    # keywords and a vector of pairs ask the same thing
    kw = with_logger(NullLogger()) do
        select(db; code="prog-T-py", dipole="dip-median", beta=[0.2, 0.3], neval=1e8)
    end
    @test kw.job_id == ["100_A0_L3", "300_A0_L2"]
    @test_logs (:warn, r"^fallback:") select(db; code="prog-T-py", dipole="dip-median", beta=0.3, neval=1e8)
    @test_throws ArgumentError select(db; result=1.0)
    @test_throws ArgumentError select(db; neval=[1e8, 4e8])
    @test_throws ArgumentError select(db; nope=1)
    @test_throws ArgumentError Database(joinpath(HERE, "missing.db"))
    # artifacts: kinds filter, and the same run asked for twice gives its files once
    grids = artifacts(db, kw; kind="vegas_grid")
    @test grids.job_id == ["100_A0_L3", "300_A0_L2"] && all(endswith.(grids.path, ".json"))
    @test nrow(artifacts(db, vcat(kw, kw); kind=["vegas_grid", "checkpoint"])) == 3
end
