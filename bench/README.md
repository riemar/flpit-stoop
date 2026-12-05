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

Two more endpoints measure one short, real I/O round trip per request. They need a Redis server and only run when
you name them in `--endpoints` (see [Short I/O: Redis](#short-io-redis)):

- `redis-sync`: a plain `def` that sends `PING` to Redis on a blocking socket and waits for `+PONG`.
- `redis-async`: the same as an `async def` on a non-blocking connection: flpit's `IO.wait_readable` in
  flpit-stoop, asyncio streams in FastAPI.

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

FastAPI on Granian is left out. On free-threaded Python, Granian runs its workers as threads of one process, each
with its own asyncio event loop. An asyncio connection belongs to the loop that opened it, so a normal FastAPI app
that shares one client fails there with more than one worker ("attached to a different loop").

`--servers stoop,uvicorn,kestrel` picks a subset, for example `--servers stoop,uvicorn`.

Each cell is the median of 3 runs of 10 s with 64 connections (`--rounds`, `--duration`, `--connections`). The
script prints requests per second and p50/p99 latency as Markdown tables, warns about any non-200 responses, and
writes the raw numbers to `--output`.

## Short I/O: Redis

`redis-sync` and `redis-async` send `PING` to Redis over pooled connections and wait for the reply. Both
frameworks speak the protocol by hand with their own I/O, so the numbers show the runtimes, not a Redis client
library. Start Redis on a core of its own, with persistence off so nothing is written to disk, and give the
servers one core less:

```bash
docker run -d --rm --name bench-redis --cpuset-cpus 3 -p 6379:6379 redis:7 --save "" --appendonly no

uv run --group bench python bench/compare_fastapi.py --endpoints redis-sync,redis-async \
    --server-cpus 0-2 --client-cpus 4-7

docker stop bench-redis
```

`BENCH_REDIS=host:port` points the servers at another Redis (default `127.0.0.1:6379`); the script checks that it
answers before it starts. FastAPI keeps one pool of asyncio streams, as a normal app would; uvicorn's workers are
separate processes, each with its own pool. flpit-stoop's non-blocking sockets belong to no loop, so all its
workers share one pool.

## ASP.NET Core on Kestrel

`--servers ...,kestrel` adds ASP.NET Core 10 on Kestrel, in a container built from `bench/aspnet` (minimal API,
the routes of `apps.py` including the Redis ones, default JSON serializer, logging off). It needs Docker on Linux;
the script builds the image on first use (`flpit-stoop-bench-aspnet`) and runs it with host networking, so no
Docker port proxy sits in the way, pinned to `--server-cpus` with `--cpuset-cpus`:

```bash
uv run --group bench python bench/compare_fastapi.py --servers stoop,kestrel \
    --server-cpus 0-3 --client-cpus 4-7
```

Every server gets one warm-up pass over all endpoints before the first measurement: .NET compiles its hot paths
again, optimized, during its first seconds under load, and without the pass the first endpoint came out about a
third too low.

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
