// The differential-test endpoints, ASP.NET Core side (the gold standard). Same intent as apps/stoop_app.py.
// Run: see tests/differential/README.md (Docker, or a local .NET 10+ SDK).
using System.Collections.Concurrent;
using System.Text.Json;
using Microsoft.AspNetCore.Http.Features;

const long Limit = 1024;

var builder = WebApplication.CreateBuilder(args);
builder.Logging.ClearProviders();
builder.Services.AddProblemDetails();  // stoop answers errors with RFC 9457 problem details too
var app = builder.Build();

// An API set up for problem details: exceptions and bodiless error responses (such as the 413 from body
// binding) get a problem details body from IProblemDetailsService, as stoop's errors do.
app.UseExceptionHandler();
app.UseStatusCodePages();

var invoked = new ConcurrentDictionary<string, int>();
void Record(HttpRequest request) =>
    invoked.AddOrUpdate(request.Headers["x-scenario"].ToString(), 1, (_, n) => n + 1);

// Per-endpoint body limit. Set before endpoint execution, so it applies while the JSON body is bound.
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
    await next(context);
});

app.MapPost("/limited", (JsonElement payload, HttpRequest request) =>
{
    Record(request);
    return Results.Json(new { keys = payload.EnumerateObject().Count() });
});

app.MapPost("/group/limited", (JsonElement payload, HttpRequest request) =>
{
    Record(request);
    return Results.Json(new { keys = payload.EnumerateObject().Count() });
});

app.MapGet("/_trace/{scenario}", (string scenario) =>
    Results.Json(new { invoked = invoked.TryGetValue(scenario, out var n) ? n : 0 }));

app.Run();
