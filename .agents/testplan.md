# flpit-stoop differential test plan

## 1. Mission

Build a **private differential-testing system** that checks whether flpit-stoop behaves like the frameworks it
claims to resemble, on the same scenarios, as observed by a client.

flpit-stoop promises two things, and each has a natural oracle:

| Area | Oracle | Why |
|---|---|---|
| HTTP pipeline: routing outcomes, limits, cancellation, timeouts, problem details, CORS, forms, server-sent events | **ASP.NET Core minimal APIs on Kestrel** (current .NET LTS) | stoop follows Kestrel's execution model and .NET's pipeline conventions |
| Dependency injection | **Microsoft.Extensions.DependencyInjection** (current .NET LTS), plus **Scrutor** for `decorate` | the container copies its semantics |
| Parameter binding, validation, OpenAPI | **FastAPI** (latest release) | stoop copies FastAPI's programming model |

The goal is not "stoop returns plausible responses". It is:

> For every behavior stoop claims to support, does it behave observably like its oracle on the same scenario,
> and is every difference deliberate and recorded?

The suite is private at first. It is not shipped in the package and not part of the default CI run, because it
needs `dotnet` and extra Python dependencies.

---

## 2. Core philosophy

### 2.1 Oracle principle

The oracle defines correct behavior for its area. Do not make stoop the source of truth.

```text
Scenario (data)
    |
    +----> stoop, direct host        --+
    +----> stoop, RSGI host          --+--> normalized observation --> strict comparison
    +----> oracle (ASP.NET / FastAPI) -+
```

When they disagree: reproduce, classify, decide whether stoop is wrong, and add a permanent regression scenario.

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

### 2.4 Never weaken the oracle to make tests pass

Do not normalize away a difference because it is inconvenient. If stoop differs on purpose, the difference goes
into the decision list (§10) with a reason. The comparator then expects that specific difference, and nothing
broader.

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
- OpenAPI: structure of the generated document for equivalent apps (FastAPI oracle).

### 3.2 Not automatically compared

- raw performance (see `bench/`);
- protocol details owned by Granian (HTTP/2 framing, TLS);
- exact wording of error messages, except where stoop claims compatibility;
- WebSocket close timing on Granian's embedded RSGI server (a known Granian behavior).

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
    servers.py         # start/stop: stoop direct, stoop RSGI, ASP.NET oracle, FastAPI oracle
    di_runner.py       # runs DI scenarios against flpit.stoop.di
    report.py          # mismatch report: scenario ID, seed, raw and normalized observations
  scenarios/
    routing.yaml  binding.yaml  bodies.yaml  forms.yaml  errors.yaml
    cancellation.yaml  middleware.yaml  di.yaml  openapi.yaml
  generated/
    test_generated.py  # Hypothesis-driven scenarios (§7)
  regression/
    test_known_cases.py
  oracles/
    aspnet/            # dotnet project: minimal APIs app with the same endpoints, plus a DI oracle program
      Oracle.sln  Web/Program.cs  Di/Program.cs
    fastapi/
      app.py           # the same endpoints, FastAPI style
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

```yaml
id: bodies/limit/chunked-one-over
endpoint: POST /limited            # max body size 1024
request:
  headers: {transfer-encoding: chunked}
  body: {repeat: "x", count: 1025, chunk: 300}
client:
  read_response: true
observe: [status, header:content-type, header:connection, json:status]
oracles: [aspnet]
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
  rejected* and the converted value with FastAPI, and the rejection location (`loc`).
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
- `INTENTIONAL`: listed below, with a reason.
- `PLATFORM`: a Python and .NET or Python-typing difference that cannot be expressed the same way.
- `INCOMPARABLE`: no meaningful equivalent in the oracle.
- `HARNESS`: the harness or an oracle app is wrong.

**Intentional differences (decided):**

| Topic | stoop | Oracle | Reason |
|---|---|---|---|
| Validation error body | RFC 9457 problem details with `errors[]` | FastAPI: `{"detail": [...]}` | the .NET convention for all errors. Compare accept/reject and `loc`, not the envelope |
| Client disconnect status | 499 (internal, never received) | ASP.NET: none / logged | not observable by the client |
| Default JSON naming | camelCase (flpit.json) | FastAPI: field names as declared | follows System.Text.Json web defaults |
| Default-valued fields | omitted (flpit.json default handling) | both include them | flpit.json default. Configurable |

**Open decisions:**

- Default body limit: stoop uses 30 MiB (31,457,280 bytes). Kestrel's `MaxRequestBodySize` default is
  30,000,000 bytes (about 28.6 MB), so either align with it or record the difference as intentional. Both use
  `null`/`None` for "unlimited".
- Uploads: stoop keeps uploaded files in memory (bounded by the limit). ASP.NET buffers large forms to disk.
  Observable only through memory use, so classify as `PLATFORM` unless streaming uploads are added.

---

## 11. Definition of "verified"

Do not claim "stoop is compatible with ASP.NET Core / FastAPI".

Claim instead:

> "flpit-stoop has been differentially tested against ASP.NET Core on .NET LTS, Microsoft.Extensions.DependencyInjection and FastAPI across the documented scenario corpus, on both of its hosts and on Python 3.13 and 3.14t. Remaining differences are classified."

"Verified" means:

- no unexplained mismatch in the executed corpus;
- no `HOST_MISMATCH`;
- the probes in §8 pass;
- generated failures are reproducible from their seed;
- every `INTENTIONAL`, `PLATFORM` and `INCOMPARABLE` case is listed.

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

Then add the DI oracle with one lifetime scenario, then FastAPI with one binding scenario. Only after all three
oracles run end to end should the corpus grow.

---

## 14. Guiding principle

> For every behavior stoop claims, does a client observe the same thing it would observe from the oracle, on
> both hosts, every time? Build the harness around that question.
