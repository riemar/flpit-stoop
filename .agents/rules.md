# AGENTS.md — AI & Contributor Guidelines

## Domain Context: FastAPI-style web framework on the flpit Task runtime
Serve HTTP with Granian and run application code on flpit's thread pool, following ASP.NET Core's Kestrel
execution model: Rust threads do I/O, pool threads run the app, and no asyncio loop sits in the request path of
the direct host. Offer a FastAPI-like programming model (decorators, typed parameters, dataclass bodies, OpenAPI)
and .NET-style infrastructure (DI, cancellation tokens, problem details, hosted services).

---

## Execution Model & Boundaries

1. **Granian dispatch thread:**
   - `make_dispatcher`'s `schedule()` runs on Granian's Python dispatch thread. It MUST stay minimal: route match
     plus one queue operation. Never run endpoint code, I/O, or anything that can block there.
2. **Fast path:**
   - A request completes synchronously in one pool work item only if the endpoint is sync, needs no body or form,
     and has no middleware (app or route). Any change that adds per-request work MUST keep that path free of
     coroutines and Task objects.
3. **Responses:**
   - Responses are written from the worker that produced them, through Granian's thread-safe `response_*` calls.
     Do not add hops back to a loop or dispatcher thread to send a response.
4. **Lazy per-request resources:**
   - Query parsing, body, form, DI scope and the disconnect watch (`cancellation_token`) MUST be created only on
     first use. A request that does not use them MUST NOT pay for them.
5. **Cancellation:**
   - Cancellation is cooperative. A client disconnect or route timeout cancels the request's token. Never kill or
     interrupt a worker thread.
6. **Context isolation:**
   - Every request runs in a fresh `contextvars.Context`. Context variables and `AsyncLocal` values MUST NOT leak
     between requests.

---

## Internals Boundary

- Private Granian APIs (`CallbackScheduler._schedule_fn`, `RSGIWorker`, `serve_mtr`, the duck-typed loop) are
  allowed **only** in `server.py` and `_io.py`. stoop uses no private flpit API; ask for a public one instead.
- Every use of a private API MUST have a public-API fallback or a pinned dependency range, and MUST be covered by
  the end-to-end tests that run against both hosts.
- `app.__rsgi__` MUST keep working with the stock `granian --interface rsgi` CLI (public RSGI only).

---

## Data & Serialization

- Dataclasses and `list[dataclass]` go through `flpit.json` with the app's `JsonSerializerOptions`. Everything
  else goes through msgspec. Do not introduce a second serializer for models.
- Encoders, decoders and parameter binders are compiled once at startup. No type inspection on the request path.
- Errors are RFC 9457 problem details. Validation failures collect **all** errors into one 422 response.

---

## Dependency Injection

- Semantics follow `Microsoft.Extensions.DependencyInjection`: last registration wins for single resolution,
  registration order for `list[T]`, scoped services are rejected from the root, captive dependencies fail
  validation, and disposal runs in reverse creation order. Provided instances are never disposed.
- `decorate()` keeps the decorated registration's lifetime. Decorations stack in call order.
- `intercept()` proxies MUST be instances of the service type.

---

## Testing Invariants

- Every feature is tested in-process (`TestServer`), and over real sockets against **both** hosts (direct and
  RSGI) whenever the behavior touches I/O: bodies, streaming, disconnects, websockets.
- The suite MUST pass on Python 3.13 (GIL) and 3.14t (free-threaded).
- Tests verify observable behavior, including execution behavior:
  - a token is cancelled when the client disconnects;
  - a 413 is returned without reading the body when Content-Length exceeds the limit;
  - scoped services are disposed after the response;
  - streaming stops after a disconnect;
  - nothing leaks between requests.
- Timing assertions use generous bounds; they detect hangs, not performance.

Rules for every test (riemar, 2026-12-05):

1. After a disconnect, the client is never a witness: no status, no body. What the server did is checked on the
   server side (signals from the test app, `TestServer.wait_idle()`).
2. Test aids don't belong in production code. `flpit.stoop.testing` doesn't count as production code.
3. Only what's meaningful and properly testable gets tested. Where a property can't be tested properly (a race
   inside a library, proving an absence, someone else's behaviour), write down why it holds instead of adding a
   test that only looks like proof.
4. `TestServer` behaves like the real server (Granian). Where it can't, the difference is documented and covered by
   a test over a real socket.
5. Every test MUST fail when the behaviour it names is removed. Check new tests by breaking that behaviour.
6. Signals, not stopwatches: wall-clock times are only generous limits against hangs, never proof of a behaviour.

---

## Commits

- Conventional commits, one line, no explanatory body unless asked.
- Group changes by purpose: one feature, fix or chore per commit.

---

## Guiding Principle

> **Correctness includes what the client observes and how the server gets there:
> no blocked dispatcher, no leaked context, no work after cancellation.**
