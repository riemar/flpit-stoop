# One API, three frameworks

The same small orders API written three times: on ASP.NET Core minimal APIs, on FastAPI and on flpit-stoop. Each is written the way that framework is normally used, not bent to look like the others. `check.py` runs the same requests against any of them, and all three pass it (checked on 2026-11-27 with ASP.NET Core 10.0.115, FastAPI on uvicorn, and stoop on Python 3.14t; CI runs it against the stoop version on every commit).

| | ASP.NET Core | FastAPI | flpit-stoop |
|---|---|---|---|
| Code | [`aspnet/Program.cs`](aspnet/Program.cs) | [`fastapi_app.py`](fastapi_app.py) | [`stoop_app.py`](stoop_app.py) |
| Run | `dotnet run --project examples/side_by_side/aspnet -- --urls http://127.0.0.1:8000` | `uv run --with fastapi --with uvicorn uvicorn examples.side_by_side.fastapi_app:app --port 8000` | `uv run stoop run examples.side_by_side.stoop_app:app --port 8000` |

Then, against a freshly started server:

```bash
python examples/side_by_side/check.py http://127.0.0.1:8000
```

## The API

`GET /orders?status=&limit=` lists orders, `GET /orders/{id}` gets one (404 as problem details if unknown), `POST /orders` creates one (201 with a `Location` header; a line needs `quantity ≥ 1`, an order needs a customer and at least one line), and `GET /orders/{id}/total` is an async endpoint that waits 20 ms for a pretend pricing service. A middleware adds an `x-elapsed-ms` header to every response. The order store and the price list are singletons.

## Where they differ

**Dependency injection.** ASP.NET Core and stoop have a container: `AddSingleton<OrderStore>()` there, `services.add_singleton(OrderStore)` here, and the endpoint just asks for an `OrderStore`. FastAPI has no container; a singleton is a dependency function cached with `lru_cache`, wired in with `Annotated[OrderStore, Depends(order_store)]`.

**Validation.** ASP.NET Core uses data annotations (`[Range(1, int.MaxValue)]`), FastAPI pydantic (`Field(ge=1)`), stoop msgspec constraints (`Annotated[int, Meta(ge=1)]`). ASP.NET Core and stoop answer an invalid body with **400** and a validation problem (`errors` by field); FastAPI answers with **422** and its own `detail` list.

**Route constraints.** `/orders/{orderId:int}` in ASP.NET Core and `/orders/{order_id:int}` in stoop: `/orders/abc` doesn't match the route, so it's a 404. FastAPI matches the path first and then fails to convert `abc`, so it's a 422.

**Cancellation.** ASP.NET Core and stoop hand the endpoint a `CancellationToken` that fires when the client goes away, and pass it to `Task.Delay` / `Task.delay`. FastAPI has no token; an endpoint that wants to stop early polls `await request.is_disconnected()` itself.

**Where the code runs.** ASP.NET Core runs every endpoint on the .NET thread pool. stoop does the same on flpit's pool, sync and async alike, in parallel on free-threaded Python. FastAPI runs `def` endpoints in a thread pool and `async def` endpoints on its single event loop, so a blocking call in an `async def` stalls every other request. That's why the stores lock: in all three, two requests can really touch them at the same time.

**Middleware.** All three wrap the request with a function that calls the next step. ASP.NET Core sets the header in `OnStarting`, because the response may already be streaming when `next` returns; FastAPI and stoop get a finished response object back (stoop: `response.set_header(...)`).

## Speed

Measured by the maintainer with `bench/compare_fastapi.py --servers stoop,kestrel` on one machine (4 server cores, Python 3.14t, Kestrel in Docker on Linux), plaintext endpoint: stoop about 113,000 req/s, ASP.NET Core on Kestrel about 217,000. Against FastAPI on uvicorn (main README, 2-vCPU sandbox): stoop is about 2× faster on `async def` endpoints and 5–11× on sync ones, depending on the endpoint and on Python 3.13 or 3.14t. The bench apps are in `bench/`; rerun them on your own hardware before quoting them.
