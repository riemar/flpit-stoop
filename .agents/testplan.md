# flpit-stoop differential test plan

## 1. Mission

Build a **private differential-testing system** that checks flpit-stoop's observable behavior against
trusted references, on the same scenarios, as a client sees it.

Unlike flpit, where .NET LINQ *is* the specification, stoop has no single framework to copy. It borrows the
Kestrel execution model and .NET's pipeline and DI conventions, and offers a FastAPI-like way of writing
endpoints. References therefore have a fixed order of authority:

| Rank | Reference | Role |
|---|---|---|
| 1 | **RFCs**: 9110 (HTTP semantics), 9112 (HTTP/1.1), 9457 (problem details), 7578 (multipart/form-data), 6266 (Content-Disposition) | **Decide.** Where an RFC specifies behavior, it wins over every framework. |
| 2 | **stoop's documented decisions** (§10) | **Decide** where the RFCs leave room and stoop has made an explicit choice. |
| 3 | **ASP.NET Core** on Kestrel (current .NET LTS), **Microsoft.Extensions.DependencyInjection**, **Scrutor** for `decorate` | **Behavioral gold standard: a firm guideline, not a law.** The default answer for everything not decided above. Deviating needs a reason, recorded in §10. |
| 4 | **FastAPI** (latest release) | **Informational only.** Shows where FastAPI users will notice a difference. Never a reason to change behavior on its own. |

Historical or compatibility quirks of a reference (for example Kestrel's 30,000,000-byte body limit, which comes
from IIS compatibility) carry no weight. stoop follows a reference because its behavior is sound, not because the
reference does it.

The question the suite answers:

> For every behavior stoop claims, does it match the RFCs, then the .NET gold standard? Is every deviation
> deliberate and recorded? And where do FastAPI users see a difference?

The suite is private at first. It is not shipped in the package and not part of the default CI run, because it
needs `dotnet` and extra Python dependencies.

---

## 2. Core philosophy

### 2.1 Reference principle

```text
Scenario (data)
    |
    +----> stoop, direct host   --+
    +----> stoop, RSGI host     --+--> normalized observation --> compare
    +----> ASP.NET Core oracle  --+         (rank 3, gold standard)
    +----> FastAPI app          --+         (rank 4, report only)
```

The RFCs are not executable. Encode their requirements as **assertions on the observation**, for example
"405 carries `Allow`" or "a problem response is `application/problem+json`". These assertions run against stoop and
the oracle alike: if ASP.NET Core violates an RFC assertion, the oracle is wrong for that scenario, not stoop.

When stoop and the gold standard disagree: reproduce, check the RFC assertions, then either fix stoop or record
the deviation in §10 with a reason. Add a permanent regression scenario either way.

### 2.2 Observable behavior over implementation

stoop does not copy ASP.NET or FastAPI internals. Compare what a client or a caller can observe:

- **HTTP:** status code, the selected headers, the body (canonical JSON, or bytes), and the order and timing of
  streamed chunks;
- **side effects:** whether the endpoint ran, whether it saw cancellation, which services were created and
  disposed, and in what order;
- **DI:** instance identity per lifetime, resolution order, validation errors, disposal order.

### 2.3 The two stoop hosts must agree with each other

The direct host and the RSGI host must produce **identical** observations for every scenario. A difference
between them is always a stoop bug (or a Granian issue to document), never an "intentional difference".

### 2.4 Never weaken a reference to make tests pass

Do not normalize away a difference because it is inconvenient. A deviation from the gold standard goes into §10
with a reason. The comparator then expects exactly that deviation, and nothing broader.

FastAPI differences are never failures. They go into a separate report section ("what FastAPI users will
notice"), which is reviewed, not enforced.

---

## 3. Scope

### 3.1 Tested

- routing: static and dynamic templates, constraints, trailing slash, 404 versus 405 (with `Allow`), HEAD;
- binding: path, query, header and cookie conversion; defaults; optional values; lists; which inputs are rejected;
- bodies: JSON dataclasses, the body size limit (Content-Length and chunked), forms, file uploads;
- results: status codes, content types, redirects, files, streaming, server-sent events;
- errors: problem details shape, validation error locations, exception handlers;
- cancellation: client disconnect, route timeouts, streaming after disconnect;
- middleware order, CORS (simple and preflight);
- DI: lifetimes, keyed services, `list[T]`, optional services, validation, disposal, decorators, proxies;
- OpenAPI: the document validates against the OpenAPI 3.1 specification, and is compared structurally with
  ASP.NET Core's generated document (`Microsoft.AspNetCore.OpenApi`). FastAPI's document is report-only.

### 3.2 Not automatically compared

- raw performance (see `bench/`);
- protocol details owned by Granian (HTTP/2 framing, TLS);
- exact wording of error messages, except where stoop claims compatibility;
- WebSocket close on the RSGI host (a Granian issue: the server's close frame isn't sent; see the
  README's known issues).

---

## 4. Strictness model

Work from easy to hard, and finish one level before starting the next.

- **Level 1 — routing outcomes:** status codes and `Allow` for GET/POST/HEAD/OPTIONS on matching and
  non-matching paths.
- **Level 2 — binding:** conversion and rejection of path, query and header values. Scalars, enums, UUIDs, dates,
  booleans (every accepted spelling), lists, optional values, defaults.
- **Level 3 — bodies:** JSON models, missing and invalid bodies, the size limit at exactly the limit, one byte
  over, and chunked. urlencoded and multipart forms, including multiple files, empty files and non-ASCII names.
- **Level 4 — DI semantics:** each lifetime alone, then combinations: decorators over each lifetime, keyed plus
  `list[T]`, captive dependencies, disposal across nested scopes.
- **Level 5 — execution semantics:** disconnect during the endpoint, during body upload, during streaming. Timeout
  versus disconnect. Disposal timing relative to the response.
- **Level 6 — compositions:** middleware plus groups plus limits plus DI in one request. Generated combinations
  (§7).
- **Level 7 — incomparable:** document and classify. Do not force a fake equivalence.

---

## 5. Test architecture

```text
tests/differential/
  harness/
    scenario.py        # Scenario model: request, client actions, expectations metadata
    observe.py         # raw HTTP client (sockets): send, stream, disconnect at a time or a byte offset
    normalize.py       # status, header allowlist, canonical JSON, chunk boundaries
    compare.py         # strict comparison plus the classification lookup (§10)
    rfc.py             # RFC requirements as assertions on observations (applied to stoop and the oracle)
    servers.py         # start/stop: stoop direct, stoop RSGI, ASP.NET oracle, FastAPI (report only)
    di_runner.py       # runs DI scenarios against flpit.stoop.di
    report.py          # mismatch report: scenario ID, seed, raw and normalized observations
  scenarios/           # TOML (read with the stdlib's tomllib, no extra dependency)
    routing.toml  binding.toml  bodies.toml  forms.toml  errors.toml
    cancellation.toml  middleware.toml  di.toml  openapi.toml
  generated/
    test_generated.py  # Hypothesis-driven scenarios (§7)
  regression/
    test_known_cases.py
  oracles/
    aspnet/            # dotnet project: minimal APIs app with the same endpoints, plus a DI oracle program
      Oracle.sln  Web/Program.cs  Di/Program.cs
    fastapi/
      app.py           # the same endpoints, FastAPI style (report only)
```

- **One app definition per oracle.** Every endpoint used by scenarios exists, with identical behavior intent, in
  `examples`-style stoop code, in `Web/Program.cs` and in `fastapi/app.py`. A scenario names the endpoint; it does
  not contain code.
- **One client for all servers.** `observe.py` speaks raw HTTP/1.1 over sockets, so every server receives
  byte-identical requests, including deliberately broken ones (invalid Content-Length, malformed multipart).

---

## 6. Oracle protocols

### 6.1 HTTP oracles

The servers are started once per test session. A scenario is:

```toml
[[scenario]]
id = "bodies-limit-chunked-one-over"
request = { method = "POST", path = "/limited", json_size = 1025, chunk = 300 }  # limit 1024
observe = ["status", "header:content-type", "json:status", "invoked"]
expect = { status_class = "content_too_large" }   # RFC-level expectation, checked on every server
references = ["rfc", "aspnet"]                     # fastapi is added automatically as report-only
```

Client actions include `disconnect_after_ms`, `disconnect_after_bytes_sent` and `read_chunks`. The endpoint
records side effects (invoked, saw cancellation, disposed) into a per-scenario trace that the harness fetches
afterwards through a test-only endpoint. The same trace endpoint exists in every oracle app.

### 6.2 DI oracle

A separate .NET console program communicates over **JSON Lines** on stdin/stdout, like flpit's LINQ oracle. Input:
registrations (service, implementation, lifetime, key, decorators) and a script of operations (`resolve`,
`resolve_all`, `create_scope`, `dispose_scope`, `build_provider validate=true`). Output: a trace of instance IDs,
exceptions (classified kind only) and disposal events. `di_runner.py` executes the same script against
`flpit.stoop.di`, and the traces are compared.

---

## 7. Generated scenarios

Use Hypothesis on top of the deterministic corpus:

- **binding:** generate values for each declared parameter type, valid and invalid. Compare *accepted versus
  rejected* and the converted value with ASP.NET Core minimal APIs; report FastAPI differences separately.
- **bodies:** generate sizes around the limit, chunk splits, multipart bodies with random binary content and
  boundary-like byte sequences.
- **DI:** generate small registration graphs (at most 6 services, all lifetimes, optional decorators) and random
  resolve/scope scripts. Compare traces with the .NET oracle.
- **compositions:** random stacks of app middleware, group middleware, limits and timeouts on one route.

Every generated failure prints its seed and a serialized scenario that can be pasted into `regression/`.

---

## 8. Execution-semantics probes

These catch the bugs that value comparisons miss:

- the endpoint is **not invoked** when Content-Length exceeds the limit;
- after a disconnect the token is cancelled within a bound (default 1 s), and no further streamed chunks are
  produced;
- with a timeout, the endpoint observes cancellation and the client gets 504, and nothing more is written after it;
- scoped services are disposed after the response is sent, in reverse creation order, exactly once;
- `contextvars` set in one request are not visible in the next (direct host, both dispatch strategies);
- an `async def` endpoint that is awaiting does not occupy a pool worker: N concurrent sleeping requests finish in
  about the time of one;
- the direct host's dispatch thread never runs endpoint code. Probe: an endpoint that blocks must not delay an
  unrelated request.

---

## 9. Reproducibility

Every mismatch report contains:

- the scenario ID and the seed;
- the serialized scenario;
- the raw observations from each server;
- the normalized observations;
- the versions of stoop, flpit, Granian, .NET and FastAPI.

A single scenario can be re-run against a single server.

---

## 10. Classification and current decisions

Each mismatch gets exactly one class:

- `BUG`: stoop is wrong. Fix it and add a regression scenario.
- `HOST_MISMATCH`: stoop's direct and RSGI hosts differ. Always a bug or a documented Granian issue.
- `RFC_ORACLE`: the gold standard violates an RFC assertion and stoop does not. stoop is right; record it.
- `DEVIATION`: stoop differs from the gold standard on purpose; listed below with a reason.
- `PLATFORM`: a Python and .NET difference that cannot be expressed the same way.
- `INCOMPARABLE`: no meaningful equivalent in the gold standard.
- `HARNESS`: the harness or an oracle app is wrong.
- `FASTAPI_INFO`: differs from FastAPI only. Report it, never fail on it.

**Deliberate deviations from the gold standard:**

| Topic | stoop | ASP.NET Core | Reason |
|---|---|---|---|
| Default body limit | 30 MiB (31,457,280 bytes) | 30,000,000 bytes | Kestrel's number comes from IIS compatibility; there is no technical reason to copy it. Both use `None`/`null` for unlimited |
| Minimum body data rate | 1 KiB/s after 10 s grace, 408 | Kestrel `MinRequestBodyDataRate`: 240 B/s after 5 s grace, 408 | same mechanism; round, more lenient numbers instead of Kestrel's |
| Client disconnect status | 499 (internal, never received) | none / logged | not observable by the client |
| Uploads | held in memory, bounded by the body limit | large forms buffered to disk | observable only through memory use (`PLATFORM` until streaming uploads exist) |
| Default-valued JSON fields | omitted (flpit.json default handling) | included | flpit.json default; configurable |
| HEAD on GET routes | served, and listed in `Allow` (`GET, HEAD`) | `MapGet` doesn't serve HEAD: 405, `Allow: GET` | RFC 9110 §9.1: general-purpose servers MUST support GET and HEAD (`RFC_ORACLE`) |

**Aligned with the gold standard (decided):**

- **Validation failures:** 400, `type` `https://tools.ietf.org/html/rfc9110#section-15.5.1`, title "One or more
  validation errors occurred.", `errors` maps each parameter name to its messages. Message texts are stoop's own
  and are not compared. (FastAPI answers 422 with a list. That difference is `FASTAPI_INFO`.)
- **Problem `type`:** the status code's RFC 9110 section (`https://tools.ietf.org/html/rfc9110#section-15.5.14` for
  413), as ASP.NET Core's problem details defaults; `about:blank` for codes RFC 9110 doesn't define (418, 429, 499).
  Found by the first differential slice against ASP.NET Core 10.0.15 (stoop sent `about:blank` everywhere).
  ASP.NET's `traceId` extension is not compared.

**Where stoop follows the RFC more closely (reported, not failing):**

- **408 without `Connection: close`:** for a too-slow request body, Kestrel answers 408 and closes the connection
  without announcing it. stoop sends `Connection: close` (RFC 9110 §15.5.9 and RFC 9112 §9.6: SHOULD).

---

## 11. Definition of "verified"

Do not claim "stoop is compatible with ASP.NET Core / FastAPI".

Claim instead:

> "flpit-stoop has been checked against the relevant RFC requirements and differentially tested against ASP.NET Core on .NET LTS and Microsoft.Extensions.DependencyInjection across the documented scenario corpus, on both of its hosts and on Python 3.13 and 3.14t. Deviations are documented with reasons; differences from FastAPI are reported."

"Verified" means:

- no unexplained mismatch in the executed corpus;
- no `HOST_MISMATCH`;
- the probes in §8 pass;
- generated failures are reproducible from their seed;
- every `DEVIATION`, `RFC_ORACLE`, `PLATFORM` and `INCOMPARABLE` case is listed.

---

## 12. Agent operating rules

**Do:**

- read the stoop source before assuming an API;
- derive the endpoint and feature inventory from the code and README, not from memory;
- keep scenarios as data and the oracle apps as thin as possible;
- test execution semantics, not only responses;
- keep failing seeds and turn real bugs into regression scenarios;
- report uncertainty explicitly;
- separate harness failures from stoop failures.

**Do not:**

- add features to stoop to make a scenario pass without saying so;
- compare error message text unless stoop claims compatibility for it;
- loosen normalization beyond the documented header allowlist;
- treat "no exception" as correctness;
- claim exhaustive correctness from finite testing.

---

## 13. First task for a fresh agent

Do not generate hundreds of scenarios first. Build the smallest end-to-end slice:

```text
one endpoint (POST /limited, body size limit)
    +
stoop direct + stoop RSGI + ASP.NET oracle app
    +
raw-socket client and normalization
    +
three scenarios: at the limit, one byte over (Content-Length), one byte over (chunked)
    +
one execution probe: the endpoint is not invoked for the Content-Length case
    +
one regression scenario
```

Status (2026-11-24): done in `tests/differential/` (stoop's two hosts, RFC assertions, the probe and a regression
scenario). Verified against ASP.NET Core 10.0.15 in Docker: all 4 scenarios agree. On the way it found one
difference, the default problem `type`, now aligned (see §10). Then routing, validation and the body data rate
(15 scenarios in all), verified the same day: 13 agree, `Allow` on a 405 is a documented deviation, and HEAD on a
GET route is `RFC_ORACLE` (ASP.NET answers 405, RFC 9110 §9.1 requires HEAD).

Then add the RFC assertions for that slice, then the DI oracle with one lifetime scenario. The FastAPI report
comes last. Only after the gold-standard path runs end to end should the corpus grow.

---

## 14. Guiding principle

> RFCs decide. .NET is the gold standard: followed by default, left only with a recorded reason. FastAPI is
> what users compare against, never what decides. Build the harness around that order.
