# Differential tests

stoop's direct host and RSGI host, checked against RFC assertions and against ASP.NET Core, the gold standard
(see `.agents/testplan.md`). This is the first slice of the plan (§13): the body size limit on `POST /limited`.

```bash
uv run pytest tests/differential                 # part of the normal test run
uv run python tests/differential/run.py          # full report, passing scenarios included
```

## The ASP.NET Core side

It runs automatically when `dotnet` (an SDK for .NET 8 or newer) is on PATH: the oracle app in
`oracles/aspnet/Web` is built once per run and started on a free port. Without dotnet it's reported as not run,
and only stoop's hosts and the RFC assertions are checked.

To run the oracle yourself, for example on another machine or another .NET version:

```bash
ASPNETCORE_URLS=http://127.0.0.1:5099 dotnet run -c Release --project tests/differential/oracles/aspnet/Web
STOOP_DIFF_ASPNET_URL=http://127.0.0.1:5099 uv run python tests/differential/run.py
```

`-p:TargetFramework=net10.0` (with `dotnet build`) compares another .NET release.

## How it fits together

- `scenarios/*.toml`: scenarios as data: request, what to observe, RFC-level expectations, regression notes.
- `apps/stoop_app.py` and `oracles/aspnet/Web/Program.cs`: the same endpoints with the same intent. Each records
  whether it was invoked per scenario (`x-scenario` header), readable through `GET /_trace/{scenario}`.
- `harness/observe.py`: one raw-socket HTTP/1.1 client, so every server gets byte-identical requests.
- `harness/normalize.py`: the comparable facts and the header allowlist (`content-type` is compared as the media
  type only).
- `harness/rfc.py`: RFC requirements, applied to every server including ASP.NET Core.
- `harness/compare.py`: comparison and classification (`HOST_MISMATCH`, `DEVIATION`, `RFC_ORACLE`, `UNEXPLAINED`).

A failing scenario prints the report from `harness/report.py`: versions, facts, raw observations and RFC findings
per server.
