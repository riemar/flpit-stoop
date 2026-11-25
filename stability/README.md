# Stability soak test

A sustained mixed load against one stoop server process, mainly to find problems in the flpit task
runtime and in the Granian bridge that only show over time: leaks, lost wake-ups, stuck requests.
This is not a benchmark.

```bash
uv run python stability/soak.py --smoke                                   # 60 s check
uv run python stability/soak.py --duration 3600 --server-cpus 0-3 --client-cpus 4-7   # 1 hour on 8 cores
uv run python stability/soak.py --duration 60 --scenarios stream_abort    # isolate one scenario
```

It starts `stability/app.py`, runs client processes that mix these scenarios:

- plain requests: json, params, async, echo, upload, invalid input, 404, 500;
- streams: complete or aborted by the client;
- slow handlers whose client disconnects;
- route timeouts;
- trickled request bodies, which the minimum body data rate must cut off;
- WebSockets;
- flpit's coordination primitives (`stability/primitives.py`), including clients that disconnect mid-wait:
  - `SemaphoreSlim`: contended async waits with a timeout and the request token, and blocking waits among them;
  - `ManualResetEvent`: a blocking handler waits for an event a timer continuation sets;
  - channels: a bounded channel with backpressure read by a background service, and request-reply over an
    unbounded channel with a `TaskCompletionSource` per request;
  - concurrent collections: dictionary, queue, stack and bag used from parallel tasks;
  - `AsyncLocal`: flows into child tasks, child changes stay there, nothing leaks between requests;
  - `when_all` / `when_any`: the losing branch is cancelled, a failing branch is observed;
  - linked token sources on a token that lives as long as the app.
- fan-out over real sockets (`stability/fanout.py`), the pattern of a pipeline step that calls a few HTTP
  services per item: a sync and an async handler each start 4 calls with `Task.run` through one shared
  sync `httpx.Client` and wait with `Task.when_all`. Each call waits 20–500 ms in `stability/upstream.py`,
  a small keep-alive HTTP server the soak test starts as its own process. Faults: a call that outlasts the
  client's read timeout (504), a connection the upstream drops mid-response (502), both in one request
  (504: the handler must cope with more than one failure), a client that leaves while its calls run. Nothing
  is mocked.

It samples the server every few seconds. It exits with 1 if any check fails:

- every response is the expected one;
- every DI scope is disposed, every stream closed, every disconnect and timeout seen as a cancellation,
  every WebSocket closed, and no body read is left on the heartbeat;
- after the idle period, the primitives are back to zero: the semaphore at its full count with no waiters
  queued, the channels drained, every request-reply answered, the collections empty, no `AsyncLocal` mismatch,
  every `when_any` loser cancelled, no registrations left on the long-lived token, and no live timers;
- memory, threads and file descriptors plateau after warm-up;
- every upstream call finishes (a client that leaves cannot stop blocking calls, but none may be lost), calls
  fail only where a fault was provoked, the connection pool is reused (new connections only replace those a
  timeout or a drop closed), and the fan-out p99 does not drift;
- the server shuts down cleanly.

Memory compares the lowest sample of the second quarter with the lowest of the last quarter: the peaks
are allocator sawtooth, the floor is what stays allocated. When the run's highest thread count comes later
than the start of the second quarter, the floor is taken from that sample on instead. The first time the pool
reaches a new number of workers, the free-threaded allocator keeps memory for them after they exit and reuses
it for the next burst (ten bursts of 100 workers on 3.14t: +23 MiB after the first, flat after the other nine),
so a late new maximum lifts the floor once without leaking. A leak still grows after the peak. Two minutes are
too short for this judgement, so the weekly CI run lasts 600 s. File descriptors are judged by trend, because
Granian leaves a bounded handful of WebSocket sockets in CLOSE_WAIT (plain RSGI apps too).

Results go to `stability/results/<timestamp>/` (`samples.csv`, `summary.json`).

## What it found so far

- **httpx's sync connection pool collapses above about 64 concurrent calls.** This happens without flpit or
  stoop: plain threads sharing one `httpx.Client` against `stability/upstream.py`, on 3.13 and 3.14t alike.

  | threads | calls/s | p99 latency added | new connections |
  |---:|---:|---:|---:|
  | 40 | 154 | 4 ms | 41 |
  | 64 | 249 | 11 ms | 65 |
  | 96 | 214 | 5.2 s | 178 |
  | 128 | 108–117 | 5.4 s | 347–353 |
  | 256 | 48–53 | 15–22 s | 506–676 |

  The same 256 threads with one raw keep-alive socket each manage 983 calls/s with under 2 ms added. The
  slow requests wait inside httpcore before they are sent, and a bigger pool does not help. httpcore assigns
  queued requests to connections in O(n²). So the soak test runs fan-out on its own users (`--fanout-users`,
  default 10: 40 calls at a time, the size of a real pipeline step), where the added latency is about 3 ms.
- **httpcore 1.0.9 has a free-threading race.** `HTTP11Connection.has_expired` reads `_expire_at` twice, and
  another thread can reset it to `None` in between: `TypeError: '>' not supported between instances of 'float'
  and 'NoneType'`, about once per 5,000–50,000 calls on 3.14t. It reproduces with plain threads, and not with
  the GIL in the same time. The soak test counts it apart (503 `httpcore-race`), so it does not hide other
  failures.
- **httpx2 (Pydantic's fork, 2.16.2) fixes both.** It reads `_expire_at` once, and its pool scales: 493
  calls/s at 128 threads and 835 at 256 (p99 +6 ms and +110 ms), one connection per thread, and no race in
  144,026 calls.

- **Aborted streams leaked about 1.4 MB each.** A failed Granian future keeps its exception without
  reporting that reference to the cyclic GC. Through the traceback, the exception pinned our frames, which
  pinned the future again: a cycle the GC cannot see. Transport errors are now re-raised as fresh
  `TransportError`s.
- **Done callbacks kept tasks alive.** Granian keeps a future's callbacks after they fire. The callback now
  lets go of its task once it has settled.
- **Cancelled body reads waited for the cyclic GC.** The body-rate wait kept the failed task in a local, and
  the task's exception held that frame through its traceback. The frame now drops the task before the
  exception leaves it, and the read is freed at once.
- **About 1 in 2,000 streamed responses never ended on free-threaded 3.14.** Granian ends a stream when
  the transport object is freed. A free-threaded object is freed by the thread that created it, and an
  idle flpit worker may not run for many seconds (flpit 0.4.2.dev3 bounds that to 0.5 s, which still
  delays about 1 stream in 1,400). Stream transports are now created on a small stoop thread that is
  woken when a stream ends.

The primitive checks were tested by seeding faults: a semaphore holder that isn't released when cancelled (count
ends at 0 of 2) and a linked token source that isn't disposed (151,327 registrations left on the long-lived token
in 20 s) both fail their check. A linked source that is cancelled but not disposed doesn't leak: flpit drops its
registrations on cancel.

## Runs

| date | where | Python, flpit | length | requests | unexpected | memory (lows) | result |
|---|---|---|---:|---:|---:|---|---|
| 2026-11-24 | 2-vCPU sandbox, all 25 scenarios incl. primitives | 3.14t, 0.4.2.dev5 | 5 min | 676,630 | 0 | −3.4% | PASSED |
| 2026-11-24 | 2-vCPU sandbox, all 25 scenarios incl. primitives | 3.13, 0.4.2.dev5 | 2 min | 277,333 | 0 | −1.0% | PASSED |
| 2026-11-24 | 8 cores (server 0–3, clients 4–7) | 3.13, 0.4.2.dev5 | 60 min | 15,527,375 | 0 | flat at 64–65 MiB after 20 min (−0.2%) | PASSED |
| 2026-11-24 | 8 cores (server 0–3, clients 4–7), Docker builds alongside for ~20 min | 3.14t, 0.4.2.dev5 | 60 min | 15,666,198 | 0 | 122 → 141 MiB, flat for the last 20 min (+3.7%) | PASSED |
| 2026-11-24 | 2-vCPU sandbox, nothing else running | 3.14t, 0.4.2.dev5 | 30 min | 3,562,999 | 0 | flat at 113–120 MiB after 9 min (+2.7%) | PASSED |
| 2026-11-24 | same, with tests and benchmarks running alongside | 3.14t, 0.4.2.dev5 | 30 min | 3,543,635 | 0 | drifted 102 → 134 MiB (+13.4%) | memory check failed |

The sandbox run's drift didn't come back on a quiet machine, and the Python heap stayed at about 3–4 MB in a
heap diff over the same load. Run soaks on an otherwise idle machine (or pinned cores) to judge memory.

The same code and load on 3.13 uses less than half the memory with almost no swing (about 2 MiB between samples,
against 30–50 MiB on 3.14t). The larger, spikier footprint is free-threaded CPython's memory management (per-thread
mimalloc heaps, frees deferred until no thread can still read an object), not a leak. Soaking scenario groups
separately on 3.14t (plain requests, streams, slow bodies and disconnects, WebSockets; 8 min each) showed no growth
in any of them.
