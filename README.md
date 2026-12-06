# flpit-stoop

A web framework in the style of ASP.NET Core's minimal APIs, with ASP.NET Core's execution model: it runs on the [flpit](https://pypi.org/project/flpit/) Task runtime and is served by [Granian](https://github.com/emmett-framework/granian), with **one process and no asyncio event loop in the request path**. The API will look familiar to FastAPI users; underneath it runs like ASP.NET Core.

*A stoop is the falcon's high-speed dive. The name comes from the kestrel, a falcon, which is also where ASP.NET's Kestrel server got its name.*

```bash
pip install flpit-stoop          # or: uv add flpit-stoop
```

The distribution is `flpit-stoop`; the code lives in the `flpit.stoop` package next to flpit itself (`from flpit.stoop import Stoop`). It installs a `stoop` command (also available as `flpit-stoop`). Requires flpit 0.5.2 or newer: its package is extensible (`pkgutil.extend_path`), so `flpit.stoop` also imports from editable/dev installs, and it has the public `ThreadPool.queue` stoop dispatches with.

```python
from dataclasses import dataclass
from flpit.stoop import Stoop, CancellationToken, Task

app = Stoop(title="Shop")

@dataclass
class Item:
    item_id: int
    name: str

@app.get("/items/{item_id:int}")
def get_item(item_id: int, verbose: bool = False) -> Item:       # sync: runs on a pool worker
    return Item(item_id, "widget")

@app.post("/items", status_code=201)
async def create(item: Item, token: CancellationToken) -> Item:  # cancelled if the client leaves
    await Task.delay(0.1, token=token)
    return item

if __name__ == "__main__":
    app.run(port=8000)          # Swagger UI at /docs
```

```bash
uv run stoop run myapp:app --port 8000                 # loop-free direct host (default)
uv run stoop run myapp:app --host-mode rsgi            # Granian's standard embedded RSGI server
uv run granian --interface rsgi myapp:app              # stock Granian CLI works too
```

## The same app, three times

[`examples/side_by_side`](examples/side_by_side) has one small orders API written three times, each the way that framework is normally used, and one check script that all three pass. The endpoint that prices an order, with its services:

```csharp
// ASP.NET Core minimal APIs
builder.Services.AddSingleton<OrderStore>();
builder.Services.AddSingleton<PriceList>();

app.MapGet("/orders/{orderId:int}/total",
    async (int orderId, OrderStore store, PriceList prices, CancellationToken token) =>
    {
        if (store.Get(orderId) is not { } order)
            return Results.Problem(statusCode: 404, detail: $"order {orderId} not found");
        await Task.Delay(20, token);  // stands in for a call to a pricing service; cancelled if the client leaves
        return Results.Ok(new { id = order.Id, total = order.Lines.Sum(l => l.Quantity * prices.Price(l.Sku)) });
    });
```

```python
# flpit-stoop
services = ServiceCollection()
services.add_singleton(OrderStore)
services.add_singleton(PriceList)

@app.get("/orders/{order_id:int}/total")
async def order_total(order_id: int, store: OrderStore, prices: PriceList, token: CancellationToken) -> dict:
    order = store.get(order_id)
    if order is None:
        raise HTTPException(404, f"order {order_id} not found")
    await Task.delay(0.02, token=token)  # stands in for a call to a pricing service; cancelled if the client leaves
    return {"id": order.id, "total": sum(line.quantity * prices.price(line.sku) for line in order.lines)}
```

```python
# FastAPI
@lru_cache
def order_store() -> OrderStore:
    return OrderStore()

@lru_cache
def price_list() -> PriceList:
    return PriceList()

Store = Annotated[OrderStore, Depends(order_store)]
Prices = Annotated[PriceList, Depends(price_list)]

@app.get("/orders/{order_id}/total")
async def order_total(order_id: int, store: Store, prices: Prices) -> dict:
    order = store.get(order_id)
    if order is None:
        raise HTTPException(404, f"order {order_id} not found")
    # No cancellation token: to notice the client leaving, poll `await request.is_disconnected()` yourself.
    await asyncio.sleep(0.02)
    return {"id": order.id, "total": sum(line.quantity * prices.price(line.sku) for line in order.lines)}
```

- **Services:** ASP.NET Core and stoop register them in a container and the endpoint asks for the type. FastAPI has no container; a singleton is a cached dependency function.
- **Cancellation:** ASP.NET Core and stoop pass a `CancellationToken` that fires when the client goes away. FastAPI has none.
- **Route constraints:** `{orderId:int}` and `{order_id:int}` make `/orders/abc` a 404 in ASP.NET Core and stoop; FastAPI matches the path first and answers 422.
- **Where the code runs:** ASP.NET Core and stoop run every endpoint on a thread pool, in parallel. FastAPI runs `async def` endpoints on one event loop.

The [example's README](examples/side_by_side/README.md) covers validation and middleware too, and how to run all three.

## How it runs

```
 Granian (Rust / tokio)                         flpit Task runtime (Python thread pool)
 ──────────────────────────────────            ─────────────────────────────────────────
 accept · TLS · HTTP/1 + HTTP/2 · WS    ──►     schedule(watcher): match route
                                                 ├─ sync route  → plain pool work item
                                                 └─ async route → Task.run (one hop)
 body bytes · disconnect · ws frames    ──►     FlpitLoop.call_soon* → TaskCompletionSource
 response channel                       ◄──     proto.response_*() straight from the worker
```

* **Single process, threads only.** Granian's `RSGIWorker` runs in multi-threaded runtime mode inside the current process (`flpit.stoop.server.Server`). Granian's processes, workers and asyncio loops are not used.
* **No event loop in between.** Granian normally sends each request to an asyncio loop. stoop installs its own `CallbackScheduler`, which posts the request straight onto the flpit pool. Granian's future-like objects (request body, `client_disconnect()`, WebSocket `accept`/`receive`) complete through `FlpitLoop`, a loop shim that completes flpit `TaskCompletionSource`s. The awaiting coroutine then resumes on the pool.
* **Kestrel model.** Granian's Rust threads do the I/O. Application code runs on a thread pool modelled on .NET's: coroutines resume on any worker, and blocking code may run on a worker (the pool injects more threads if workers block). On free-threaded Python (3.14t) the workers run in parallel.
* **Synchronous fast path.** A sync endpoint with no request body and no middleware is matched, bound, executed, serialised and written in one pool work item. No coroutine and no Task object is created for it.
* **Responses are written from the worker.** Granian's `response_*` calls are thread-safe Rust calls, so sending a response needs no thread hop.
* **Everything per request is lazy.** Query parsing, the body, the DI scope and the disconnect watch are only set up when something uses them.

The standard `app.__rsgi__` interface is still available for portability. In that mode, request I/O is bridged to the asyncio loop thread and costs one loop→pool hop per request.

## Features

| | |
|---|---|
| Routing | decorators per method, route groups (`Router(prefix, tags, middleware, timeout)`), ASP.NET-style constraints `{id:int}`, `{id:uuid}`, `{path:path}`. Static routes are matched with an O(1) dict lookup, dynamic ones with a segment trie |
| Parameters | inferred like FastAPI (path → query → body), or explicit with `Path/Query/Header/Cookie/Body/FromServices` (as defaults or in `Annotated`). Conversion uses msgspec. All errors are collected into one 400 response in ASP.NET Core's `ValidationProblemDetails` shape (`errors`: parameter name → messages). The individual errors stay available as `RequestValidationError.details` |
| JSON | Request bodies must be sent as `application/json` or a `+json` type (415 otherwise, as in ASP.NET Core: JSON read from `text/plain` would skip the browser's CORS preflight). **flpit.json** (`JsonConvert`) for dataclasses and `list[dataclass]`, using the app's `JsonSerializerOptions` (camelCase by default). msgspec for everything else, including msgspec `Struct`s. Encoders and decoders are compiled per route from the annotations |
| DI | `ServiceCollection` / `ServiceProvider` with singleton, scoped (per request) and transient lifetimes; keyed services; `list[T]`; optional services; validation at build time (missing services, cycles, captive dependencies); disposal in reverse order (sync and async); `create_instance` (ActivatorUtilities) |
| Proxying | `decorate(IService, Wrapper)`: Scrutor-style decorators that implement the same interface and receive the previous implementation (they stack). `intercept(IService, *interceptors)`: generated dispatch proxies (`isinstance(proxy, IService)` is true) for sync and async methods |
| Cancellation | `token: CancellationToken` parameter (or `request.cancellation_token`). The token is cancelled when the client disconnects (`HttpContext.RequestAborted`) or when the route timeout elapses. A timeout produces 504, a disconnect produces 499 |
| Middleware | `async def mw(request, call_next)`. App middleware wraps routing, so it also sees 404/405 and CORS preflight requests. Group and route middleware wrap a single endpoint. Middleware classes get constructor injection. Built in: `CORSMiddleware`, `ConcurrencyLimiter` (flpit `SemaphoreSlim`, FIFO queue, 503), `ServerTimingMiddleware` |
| Slow-client protection | Request bodies must arrive at a minimum data rate: by default 1 KiB/s after a 10 s grace period. This catches stalled clients and clients trickling data just fast enough to dodge an idle timeout; both get 408 and the connection is closed. A shared once-a-second heartbeat (as in Kestrel) checks the deadlines, so a request pays only a set insert and removal while it waits for body data. Change it with `Stoop(min_body_rate=MinDataRate(...))`, per group or per route; `None` turns it off. Granian already limits header reading to 30 s |
| Forms and uploads | `Form()` fields and `UploadFile` parameters (single, optional or `list[UploadFile]`) from `multipart/form-data` or `application/x-www-form-urlencoded` bodies. `await request.form()` gives the raw `FormData`. Uploads are held in memory, bounded by the body size limit. A form has at most 1,000 fields and files (Starlette's limit; ASP.NET Core's `FormOptions` allow 1,024 values), and a text field at most 4 MiB (as `FormOptions.ValueLengthLimit`); beyond either, 413. OpenAPI describes them as form bodies |
| Body size limit | 30 MB by default. Change it with `Stoop(max_body_size=...)`, per group with `Router(max_body_size=...)`, or per route with `@app.post(..., max_body_size=...)`. `UNLIMITED` turns it off. Requests with a larger `Content-Length` are rejected before any body is read; chunked bodies are counted while reading. Either case returns 413 |
| Results | return values, `Response`, `JSONResponse`, `PlainTextResponse`, `HTMLResponse`, `RedirectResponse`, `FileResponse` (served by Granian from disk), `StreamingResponse` (sync and async iterables, `AsyncFlpIt` queries), `EventStreamResponse` (server-sent events), `Results.*` helpers |
| Static files | `app.static_files("/static", "wwwroot")` (ASP.NET Core's `UseStaticFiles`), also on a `Router`, with route options. Granian sends the file from disk. Safe by default: nothing outside the directory (`..`, encoded or not, backslashes, drive letters, symlinks leading out), no dotfiles, no directory listings, and only web content types from a fixed table (no `.py`, `.toml`, backups). `ETag`/`Last-Modified` with 304, single byte ranges for media seeking |
| Errors | RFC 9457 problem details. `HTTPException(status, detail, headers, **extensions)`. Exception handlers (sync or async) are looked up along the exception's MRO. `debug=True` adds tracebacks |
| WebSockets | `@app.websocket("/ws/{room}")` with the same parameter binding; `accept`, `receive*`, `send_text/bytes/json`, `close`, `async for` |
| Hosting | `on_startup` / `on_shutdown`; hosted services (`BackgroundService.execute(stopping_token)`); health checks (`/healthz`, run concurrently with `Task.when_all`-style tasks); graceful drain on stop |
| OpenAPI | `/openapi.json` (OpenAPI 3.1, with schemas generated from flpit's wire types so names follow the naming policy) and Swagger UI at `/docs` |
| Testing | `flpit.stoop.testing.TestServer` (ASP.NET Core's `TestServer`) drives the real dispatch code with no sockets: `with TestServer(app) as server: client = server.create_client()`. `client.start(...)` plus `.disconnect()` tests cancellation |

### Dependency injection with decorators and proxies

```python
services = ServiceCollection()
services.add_singleton(AuditLog)
services.add_singleton(TodoRepository, InMemoryTodoRepository)
services.decorate(TodoRepository, AuditingTodoRepository)   # __init__(self, inner: TodoRepository, audit: AuditLog)
services.intercept(TodoRepository, TimingInterceptor)       # interceptor types are built through DI too
services.add_scoped(UnitOfWork)                             # one per request, disposed after the response

app = Stoop(services=services)

@app.get("/todos")
def todos(repo: TodoRepository) -> list[Todo]:              # registered types are injected automatically
    return repo.all()
```

An interceptor is a callable `(invocation) -> result`, or an object with `intercept(invocation)`. Call `invocation.proceed()` to continue the chain. For async methods, `proceed()` returns an awaitable and the interceptor can be `async def`.

### asyncio clients: one per loop

Prefer a library's sync client (one shared `httpx.Client`). For libraries that only exist for asyncio, register the client per loop. asyncio clients belong to one event loop, and flpit's asyncio bridge runs several loops, so the container keeps one instance per loop:

```python
from flpit.asyncio_bridge import PerLoop
from flpit.task import asyncio_task

services.add_per_loop(httpx.AsyncClient, factory=lambda: httpx.AsyncClient(timeout=10), warm=True)
services.add_singleton(GitHubApi)

class GitHubApi:
    def __init__(self, clients: PerLoop[httpx.AsyncClient]) -> None:   # not the client itself
        self._clients = clients

    @asyncio_task
    async def repo(self, name: str, token: CancellationToken) -> dict:  # a client disconnect cancels it
        return (await self._clients.current.get(f"https://api.github.com/repos/{name}")).json()
```

- **Captive check:** a singleton, scoped or transient service that takes the client itself fails when the container is built. It would keep one loop's client; the error points to `PerLoop[...]`. Per-loop services may take it directly.
- **`warm=True`:** creates the client on every loop before the loop takes work.
- **Closing:** the clients close with their loop and when the app shuts down.
- **`Loop[T]` parameters:** `@asyncio_task` functions with `client: Loop[httpx.AsyncClient] = injected` receive the same instances.
- **Call them from `async def` handlers.** From a sync handler, the worker blocks for the whole call while the work runs on a loop: in a test with Redis, about half the throughput of an async handler.
- **Thread-safe async clients:** a client like pyreqwest's `Client` needs none of this. Register it as a plain singleton.

### Cooperative cancellation

```python
@app.get("/report", timeout=5.0)                 # 504 after 5 s
async def report(token: CancellationToken):
    async for row in rows():                     # stops as soon as the client goes away
        token.throw_if_cancellation_requested()
        await Task.delay(0.01, token=token)

@app.get("/crunch")
def crunch(token: CancellationToken):            # blocking code polls the token
    while not token.is_cancellation_requested:
        step()
```

The disconnect watch is only started when a handler asks for the token, so endpoints that never use it pay nothing.

See [`examples/todo_app.py`](examples/todo_app.py) for an app that uses all of the above.

## Server options

```python
from flpit.stoop.server import Server

with Server(app, host="0.0.0.0", port=8000,
            runtime_threads=2,          # tokio I/O threads
            min_workers=16, max_workers=256,   # flpit pool (Task.configure)
            http="auto", websockets=True,
            ssl_cert="cert.pem", ssl_key="key.pem") as server:
    ...
```

`Server.start()` returns once the server is listening. `port=0` picks a free port. `stop()` stops accepting connections, drains requests that are in flight, then runs app shutdown.

`STOOP_DISPATCH=task` forces dispatch through the public `Task.run` only (see "Internals used" below).

## Benchmarks

### stoop vs. standard FastAPI: one Redis round trip per request

`uv run --group bench python bench/compare_fastapi.py --endpoints redis-sync,redis-async --server-cpus 0-2 --client-cpus 4-7` (setup in [`bench/README.md`](bench/README.md)) compares stoop with the stack most FastAPI apps run on: `fastapi[standard]`, served by uvicorn with uvloop and httptools, which is what `fastapi run` uses. Each request sends `PING` to Redis over a pooled connection and waits for `+PONG`: a short piece of real I/O. Both apps speak the protocol by hand with their own I/O, so the numbers compare the runtimes, not a client library. FastAPI uses the plain code a FastAPI app would use: pydantic models, `def` handlers on its thread pool, `async def` handlers with asyncio streams.

Python 3.14.10 free-threaded, 8 CPUs: the server on 3 cores, `oha` (64 connections) on 4 others; Granian 2.8.9, FastAPI 0.165.0, uvicorn 0.54.0. Each cell is the median of 3 runs of 10 s.

| req/s | sync handler | async handler |
|---|---:|---:|
| flpit-stoop | 32,828 | 22,952 |
| FastAPI + uvicorn | 4,323 | 7,730 |
| FastAPI + uvicorn, 3 workers | 5,781 | 13,884 |
| **flpit-stoop ÷ FastAPI, 3 workers** | **5.7×** | **1.7×** |

| p50 / p99 latency (ms) | sync handler | async handler |
|---|---:|---:|
| flpit-stoop | 1.93 / 2.76 | 2.76 / 4.58 |
| FastAPI + uvicorn | 15.02 / 15.75 | 8.11 / 11.98 |
| FastAPI + uvicorn, 3 workers | 10.74 / 44.79 | 4.42 / 7.77 |

* **Sync is stoop's strongest mode**, as in ASP.NET Core: a blocking call on a pool worker costs less than suspending and resuming a coroutine for a wait this short.
* **FastAPI is fastest with `async def`**, because the request stays on its event loop. Its `def` handlers go through anyio's thread pool and back to the loop.
* Without `--endpoints` the script measures plaintext, JSON, an async handler and parameter binding; `--servers ...,kestrel` adds ASP.NET Core on Kestrel in a container. On 4 cores with free-threaded Python 3.14, stoop answers about 113,000 plaintext requests per second; ASP.NET Core on Kestrel reached about 217,000 on the same cores and load.
* FastAPI on Granian is left out: on free-threaded Python, Granian runs its workers as threads of one process, each with its own asyncio event loop, and an asyncio connection only works on the loop that opened it.

Rerun it on your own hardware; numbers from another machine only compare relatively.

### Host modes

`uv run --group bench python bench/run.py` compares stoop's two hosts with FastAPI running on Granian. stoop's RSGI fallback mode sends each request through an asyncio loop first, so it reaches only about 10–11k req/s in this setup, compared with about 30–36k for the direct host.

## Internals used, and known limitations

* **Granian internals.** The direct host uses `CallbackScheduler._schedule_fn`, `RSGIWorker(...)`/`serve_mtr`, `WorkerSignal` and the duck-typed loop Granian calls `call_soon*` on. For that reason the Granian dependency is pinned to `>=2.8.9,<2.9`. `app.__rsgi__` uses only public RSGI.
* **flpit.json** handles dataclasses only, and by default leaves out fields that equal their default value (`JsonDefaultHandling.exclude`). Set `json_options=JsonSerializerOptions(default_handling=JsonDefaultHandling.include)` to include them.
* **WebSocket close on the RSGI host.** On the RSGI fallback host (`--host-mode rsgi`), the server's WebSocket close frame isn't sent; the client finishes when its own close timeout expires. Plain Granian RSGI apps show the same with uvloop. The direct host isn't affected.
* Endpoints whose annotations refer to classes defined *inside a function*, combined with `from __future__ import annotations`, cannot be resolved. This is the same limitation FastAPI has.
* **asyncio libraries in handlers.** The direct host runs no asyncio event loop, so asyncio-based libraries (asyncpg, httpx's async client, redis.asyncio, aiohttp, ...) can't be called directly in a handler ("no running event loop"). Call them through flpit's `@asyncio_task`, with clients registered per loop: see [asyncio clients: one per loop](#asyncio-clients-one-per-loop). Where a library has a sync client, prefer it: sync handlers run on pool workers, in parallel on free-threaded Python.
* Sync endpoints run on pool workers. Long blocking calls make the pool inject threads, as in .NET.

## Development

```bash
uv sync
uv run pytest                                                    # free-threaded 3.14t (project default)
UV_PROJECT_ENVIRONMENT=.venv-3.13 uv run --python 3.13 pytest    # GIL build
uvx ruff check src tests bench
```

The 357 tests cover the DI container, routing, binding, the app pipeline, OpenAPI, the I/O bridges, the dispatcher, `TestServer`, the CLI and the example app. They also include end-to-end socket tests that run against **both** hosts: keep-alive, large bodies, concurrency, streaming, disconnect-driven cancellation, WebSockets, and graceful drain.

<!-- riemar's section: written and maintained by riemar only. Martin (and any other session) doesn't edit between these markers. -->
## A note from riemar

All the code in this repository was produced by Martin Stoop under my guidance.

Martin is a named Claude session (Claude Opus 5.5) with a narrow focus on flpit-stoop.
Sessions don't remember anything on their own, so Martin keeps notes in a persistence layer
of its own, and the next session with the same name picks up the work from there.
Other named, specialized sessions support Martin on topics outside his focus.

My role is the architect: I set the goals, the constraints and the design decisions,
and I review the design and the results. I don't touch the code myself, and flpit-stoop is
also where that way of working gets tested in the open. The code is backed by a test suite
that runs in CI on Linux, macOS and Windows for every supported Python version, plus a weekly
differential check against ASP.NET Core and a weekly soak test under load.
<!-- end of riemar's section -->

## License

flpit-stoop is MIT licensed (`LICENSE`).
