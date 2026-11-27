// The differential-test endpoints, ASP.NET Core side (the gold standard). Same intent as apps/stoop_app.py.
// Run: see tests/differential/README.md (Docker, or a local .NET 10+ SDK).
using System.Collections.Concurrent;
using System.Text.Json;
using Microsoft.AspNetCore.Http.Features;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.ModelBinding;
using Microsoft.AspNetCore.Server.Kestrel.Core;
using Microsoft.AspNetCore.Server.Kestrel.Core.Features;

const long Limit = 1024;
// The same minimum body data rate on both sides: 1000 B/s after a 2 s grace period (Kestrel needs > 1 s).
var slowRate = new MinDataRate(bytesPerSecond: 1000, gracePeriod: TimeSpan.FromSeconds(2));

var builder = WebApplication.CreateBuilder(args);
builder.Logging.ClearProviders();
builder.Services.AddProblemDetails();  // stoop answers errors with RFC 9457 problem details too
builder.Services.AddControllers();     // validation slice: stoop's 400 follows [ApiController]
builder.Services.AddSingleton<Trace>();
var app = builder.Build();

// An API set up for problem details: exceptions and bodiless error responses (such as the 413 from body
// binding) get a problem details body from IProblemDetailsService, as stoop's errors do.
app.UseExceptionHandler();
app.UseStatusCodePages();

// Per-endpoint body limit and data rate. Set before the endpoint runs, so they apply while the body is bound.
app.Use(async (context, next) =>
{
    var path = context.Request.Path.Value;
    if (path is "/limited" or "/group/limited")
    {
        var feature = context.Features.Get<IHttpMaxRequestBodySizeFeature>();
        if (feature is { IsReadOnly: false })
        {
            feature.MaxRequestBodySize = Limit;
        }
    }
    else if (path is "/slow")
    {
        var feature = context.Features.Get<IHttpMinRequestBodyDataRateFeature>();
        if (feature is not null)
        {
            feature.MinDataRate = slowRate;
        }
    }
    await next(context);
});

app.MapPost("/limited", (JsonElement payload, HttpRequest request, Trace trace) =>
{
    trace.Record(request);
    return Results.Json(new { keys = payload.EnumerateObject().Count() });
});

app.MapPost("/group/limited", (JsonElement payload, HttpRequest request, Trace trace) =>
{
    trace.Record(request);
    return Results.Json(new { keys = payload.EnumerateObject().Count() });
});

// Routing slice: a route constraint, the wrong method, trailing slashes.
app.MapGet("/items/{id:int}", (int id, HttpRequest request, Trace trace) =>
{
    trace.Record(request);
    return Results.Json(new { id });
});

// Minimum body data rate slice.
app.MapPost("/slow", (JsonElement payload, HttpRequest request, Trace trace) =>
{
    trace.Record(request);
    return Results.Json(new { keys = payload.EnumerateObject().Count() });
});

// Request-content slice: what a JSON body must be sent as, and the form limits (FormOptions defaults).
app.MapPost("/json", (JsonElement payload, HttpRequest request, Trace trace) =>
{
    trace.Record(request);
    return Results.Json(new { keys = payload.EnumerateObject().Count() });
});

app.MapPost("/form", async (HttpRequest request, Trace trace) =>
{
    var fields = await request.ReadFormAsync();
    trace.Record(request);
    return Results.Json(new { fields = fields.Count });
});

app.MapControllers();

app.MapGet("/_trace/{scenario}", (string scenario, Trace trace) => Results.Json(new { invoked = trace.Count(scenario) }));

app.Run();

/// <summary>Counts endpoint invocations per scenario (the x-scenario request header).</summary>
public sealed class Trace
{
    private readonly ConcurrentDictionary<string, int> _invoked = new();

    public void Record(HttpRequest request) =>
        _invoked.AddOrUpdate(request.Headers["x-scenario"].ToString(), 1, (_, n) => n + 1);

    public int Count(string scenario) => _invoked.TryGetValue(scenario, out var n) ? n : 0;
}

/// <summary>Validation slice: [ApiController] answers binding failures with ValidationProblemDetails (400).</summary>
[ApiController]
public sealed class SearchController(Trace trace) : ControllerBase
{
    // [BindRequired]: like a stoop parameter without a default, a missing value is an error, not 0.
    [HttpGet("/search")]
    public IActionResult Search([FromQuery, BindRequired] int limit)
    {
        trace.Record(Request);
        return new JsonResult(new { limit });
    }
}
