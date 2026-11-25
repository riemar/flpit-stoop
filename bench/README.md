# Benchmarks

`compare_fastapi.py` compares flpit-stoop with standard FastAPI (`fastapi[standard]`: uvicorn, uvloop,
httptools). It covers four endpoints:

- `plaintext`: returns a fixed string.
- `json`: returns one object.
- `async`: an `async def` endpoint that awaits once and returns one object. The await is a real suspension on
  both sides (`Task.yield_now()` in flpit-stoop, `asyncio.sleep(0)` in FastAPI): the coroutine gives up control
  and is resumed, so the route measures what an await costs, not just a function declared `async`.
- `params`: binds a path parameter and two query parameters.

The same endpoints are implemented in `apps.py`, each the idiomatic way for its framework.

## What you need

- **A native load generator.** The script uses [`oha`](https://github.com/hatoo/oha) or `wrk` when either is
  installed, and prefers `oha`. Without one it falls back to `loadgen.py`, written in Python, which saturates
  long before the server does and understates the faster server.
  - `oha`: `cargo install oha`, `brew install oha`, or a binary from its GitHub releases.
  - `wrk`: `apt install wrk` or `brew install wrk`.
- **Linux, for CPU pinning.** `taskset` (part of util-linux) keeps the server and the load generator on separate
  cores. Without pinning they compete for the same CPUs and the numbers get noisy.
- **The bench dependencies:** `uv sync --group bench`.

## Running it on an 8-core machine

```bash
# free-threaded 3.14t (the project default)
uv run --group bench python bench/compare_fastapi.py --server-cpus 0-3 --client-cpus 4-7 --output results-314t.json

# GIL build 3.13, which most FastAPI deployments use
UV_PROJECT_ENVIRONMENT=.venv-3.13 uv run --group bench --python 3.13 \
    python bench/compare_fastapi.py --server-cpus 0-3 --client-cpus 4-7 --output results-313.json
```

The servers get 4 cores and `oha` gets the other 4. The script then compares:

- **flpit-stoop:** one process. Its Granian I/O threads default to half the server cores, which you can change
  with `--runtime-threads`. The flpit pool sizes itself.
- **FastAPI + uvicorn:** one worker, the `fastapi run` default.
- **FastAPI + uvicorn, 4 workers:** one process per server core. This is the usual way to use more than one core
  on the GIL build, and the fair comparison for flpit-stoop's multi-threaded single process.
- **FastAPI + granian, 1 and 4 workers:** FastAPI on the same server as flpit-stoop, through Granian's standard
  ASGI interface. This separates what the server contributes from what the framework and asyncio cost.

`--servers stoop,uvicorn,granian` picks a subset, for example `--servers stoop,granian`.

Each cell is the median of 3 runs of 10 s with 64 connections (`--rounds`, `--duration`, `--connections`). The
script prints requests per second and p50/p99 latency as Markdown tables, warns about any non-200 responses, and
writes the raw numbers to `--output`.

## For trustworthy numbers

- Close browsers, IDEs and other busy programs. On a laptop, plug in the power supply.
- Check that each run reports **no errors**. A result with errors means the setup is wrong, not that the server is
  fast.
- Try `--connections 256`, and both `--runtime-threads 1` and `--runtime-threads 4`. The best settings differ
  between machines.
- On a hybrid CPU (performance and efficiency cores), pin both sides to performance cores of the same kind.

## Other scripts

- `run.py` compares flpit-stoop's two hosts, direct and RSGI, with FastAPI on Granian.
- `ab.py` compares the two dispatch strategies of the direct host.
