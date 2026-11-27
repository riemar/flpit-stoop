# Differential tests

stoop's direct host and RSGI host, checked against RFC assertions and against ASP.NET Core, the gold standard
(see `.agents/testplan.md`). The slices so far, one file each in `scenarios/`: body size limits, minimum body data rate, routing, validation, and request content (what a JSON body must be sent as, and the form limits).

```bash
uv run pytest tests/differential                 # part of the normal test run
uv run python tests/differential/run.py          # full report, passing scenarios included
```

## The ASP.NET Core side

The oracle is an ASP.NET Core app (`oracles/aspnet/Web`) on .NET 10 or newer. By default it runs in Docker, so no
local .NET SDK is needed:

```bash
uv run python tests/differential/run.py                            # Docker if available, else a local SDK
STOOP_DIFF_ASPNET=docker uv run python tests/differential/run.py   # Docker only; an error if it can't start
STOOP_DIFF_DOTNET=11.0 uv run python tests/differential/run.py     # a newer .NET (image tags and target)
```

The first run builds the image `stoop-diff-aspnet:net10.0` from `oracles/aspnet/Dockerfile` (it pulls
`mcr.microsoft.com/dotnet/sdk` and `aspnet`); later runs reuse Docker's cache. Each run starts a container on a
free local port and stops it afterwards.

`STOOP_DIFF_ASPNET` chooses where the oracle comes from:

| value | oracle |
|---|---|
| `auto` (default) | Docker if the daemon answers, else a local .NET SDK of that version or newer, else not run |
| `docker` | Docker only |
| `dotnet` | the local SDK only |
| `off` | not run (normal CI does this; the comparison runs in `.github/workflows/differential.yml`) |

When Docker or the SDK is there but the oracle can't start, the run stops with the build or container output, rather
than quietly skipping the gold standard. To use an oracle you started yourself:

```bash
docker build -t stoop-diff-aspnet:net10.0 tests/differential/oracles/aspnet
docker run --rm -p 127.0.0.1:5099:8080 stoop-diff-aspnet:net10.0
STOOP_DIFF_ASPNET_URL=http://127.0.0.1:5099 uv run python tests/differential/run.py
```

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
